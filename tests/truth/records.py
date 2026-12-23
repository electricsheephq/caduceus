"""Numbers from medical records: lab results through FHIR files, comparisons around a medicine, and the printed brief.

What the answers are held to, worked out here from the wire files and never from Caduceus's own code:
- a result is one blood draw; two hospitals sending the same draw (same test, same instant, same value) is still one;
- a later corrected, amended or final version of a resource replaces its earlier version; entered-in-error removes it;
- op=labs may leave a result out of ``points`` only when ``unplotted_points`` or ``other_units`` says so;
- asking for a test by name means that test, not a longer name that contains the word, and every result of it;
- a printed brief row must be a true result, on the patient's own calendar day, as it was recorded; a result left out
  of a brief table must be mentioned there. Converted values may be rounded to two decimals, recorded ones not;
- compare: whole days, 28 before the pivot, and after it up to the newest data (28 to 365 days); day values are the
  mean of that day's readings; the slope is least squares per week; the halves split the after window in the middle;
- a medicine's start is the day the current course began. A renewed prescription is not a new start.
Assumptions where the docs are silent: NGSP % = 0.09148 * IFCC + 2.152 (allowed 0.03 off), glucose 18.0156 mg/dL per
mmol/L (allowed 0.1% off). Cases docs/contracts.md lists as known limits are still reported, marked ``documented``.
"""
from __future__ import annotations

import html
import json
import random
import re
import zipfile
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median
from zoneinfo import ZoneInfo

from .common import Home, Violation, close
import caduceus.brief  # noqa: E402,F401  (loaded before Home freezes the calendar: freeze only reaches loaded modules)

SURFACE = "records"
LOINC = "http://loinc.org"
TODAY = date(2026, 3, 10)

# key: (LOINC, usual name, other hospital's name, unit, low, high, decimals, reference range,
#       SI (code, unit, factor from the usual unit) or None, other spellings of the usual unit)
LABS = {
    "a1c": ("4548-4", "Hemoglobin A1c", "HEMOGLOBIN A1C", "%", 5.0, 10.5, 1, (4.0, 5.6),
            ("59261-8", "mmol/mol", None), ("% of total Hgb",)),
    "glucose": ("2345-7", "Glucose", "GLUCOSE LEVEL", "mg/dL", 70, 240, 0, (70, 99),
                ("14749-6", "mmol/L", 1 / 18.0156), ("mg/dl", "MG/DL")),
    "ldl": ("13457-7", "LDL Cholesterol", "LDL CHOL CALC", "mg/dL", 50, 190, 0, (0, 99),
            ("39469-2", "mmol/L", 1 / 38.67), ("mg/dl", "MG/DL")),
    "vldl": ("13458-5", "VLDL Cholesterol", "VLDL CHOL", "mg/dL", 8, 45, 0, (5, 40),
             ("25371-6", "mmol/L", 1 / 38.67), ("mg/dl",)),
    "hdl": ("2085-9", "HDL Cholesterol", "HDL CHOL", "mg/dL", 30, 90, 0, (40, None),
            ("14646-4", "mmol/L", 1 / 38.67), ("mg/dl",)),
    "hgb": ("718-7", "Hemoglobin", "HGB", "g/dL", 11, 17, 1, (12.0, 16.0), ("20509-6", "g/L", 10.0), ("g/dl", "gm/dL")),
    "creatinine": ("2160-0", "Creatinine", "CREATININE, SERUM", "mg/dL", 0.5, 1.8, 2, (0.57, 1.0),
                   ("14682-9", "umol/L", 88.42), ("mg/dl", "MG/DL")),
    "ucreat": ("2161-8", "Creatinine, Urine", "URINE CREATININE", "mg/dL", 20, 250, 0, None, None, ()),
    "eag": ("27353-2", "Estimated Average Glucose", "EST AVG GLUCOSE", "mg/dL", 97, 250, 0, None, None, ()),
    "tsh": ("3016-3", "TSH", "THYROID STIMULATING HORMONE", "mIU/L", 0.004, 6.0, 3, (0.45, 4.5), None, ("uIU/mL",)),
    "wbc": ("6690-2", "WBC", "WHITE BLOOD CELL COUNT", "10*3/uL", 3.5, 12, 1, (4.0, 10.5), None,
            ("10^3/uL", "K/uL", "x10E3/uL", "10*9/L")),
    "vitd": ("1989-3", "Vitamin D, 25-Hydroxy", "VITAMIN D 25 OH", "ng/mL", 9, 70, 0, (30, 100),
             ("68438-1", "nmol/L", 2.496), ()),
}
SECOND_CODE = {"creatinine": "38483-4", "glucose": "41653-7", "hgb": "59260-0", "tsh": "11580-8", "vitd": "62292-8"}
ASK = {"a1c": "HbA1c", "glucose": "glucose", "ldl": "LDL", "hgb": "hemoglobin", "creatinine": "creatinine", "tsh": "TSH",
       "wbc": "WBC", "hdl": "HDL", "vitd": "Vitamin D"}
BRIEF = {"HbA1c": "a1c", "Glucose": "glucose", "LDL cholesterol": "ldl"}
SPECIALTY = {"endocrinology": ("a1c", "glucose", "tsh", "vitd"), "cardiology": ("ldl", "hdl"),
             "nephrology": ("creatinine",), "oncology": ("hgb", "wbc")}
DRUGS = (("semaglutide", "Ozempic 0.5 mg/dose pen", "semaglutide"), ("metformin", "metformin 500 mg tablet", "metformin"),
         ("lisinopril", "lisinopril 10 mg tablet", "lisinopril"), ("atorvastatin", "Lipitor 20 mg tablet", "Lipitor"))
ZONES = ("America/New_York", "America/Los_Angeles", "America/Chicago", "Europe/London", "Europe/Berlin", "Asia/Tokyo")

FAULTS = ("other-units", "unit-spelling", "no-unit", "comparator", "value-string", "value-integer", "same-draw-two-hospitals",
          "corrected", "corrected-then-old-copy", "correction-moves-date", "retracted", "retracted-then-old-copy",
          "cancelled", "preliminary-then-final", "revised-final", "rotating-urn", "partial-date", "near-midnight",
          "second-code", "local-code", "uncoded", "panel", "single-interpretation", "two-ranges", "range-other-unit",
          "many-results", "repeat-import", "rewrapped-import", "truncated-file", "refills", "medication-reference",
          "same-day-two-hospitals",
          "medication-month-only", "start-date-corrected", "restarted", "dose-changed", "effective-instant", "tiny-value")

# (place, symptom, tag of the copy) -> (kind, rule, realism). Anything not listed keeps its raw name and is looked into.
DOCUMENTED = "documented known limit: "
RULES = {
    ("labs", "duplicate", "same-draw-two-hospitals"): ("SILENT_WRONG", "same-draw-counted-twice-when-time-written-differently", "plausible"),
    ("labs", "wrong", "preliminary-then-final"): ("SILENT_WRONG", "preliminary-result-still-shown", "plausible"),
    ("labs", "wrong", "revised-final"): ("SILENT_WRONG", "replaced-version-still-shown", "plausible"),
    ("labs", "wrong", "correction-moves-date"): ("SILENT_WRONG", "corrected-date-leaves-old-result", "plausible"),
    ("labs", "wrong", "rotating-urn"): ("SILENT_WRONG", "correction-missed-when-export-renames-resources", "plausible"),
    ("labs", "wrong", "retracted-then-old-copy"): ("SILENT_WRONG", "withdrawn-result-returns-from-older-file", "plausible"),
    ("labs", "missing", "value-integer"): ("SILENT_MISSING", "integer-value-dropped", "ghost"),
    ("labs", "missing", "failed-import"): ("SYNC_ONLY", "one-old-style-interpretation-stops-the-file", "plausible"),
    ("labs", "wrong-date", "effective-instant"): ("SILENT_WRONG", "instant-ignored-issue-date-used", "ghost"),
    ("name", "other-test", None): ("SILENT_WRONG", "name-answers-with-another-test", "common"),
    ("name", "missing", "value-integer"): ("SILENT_MISSING", "integer-value-dropped", "ghost"),
    ("name", "missing", None): ("SILENT_MISSING", "name-drops-second-code", "plausible"),
    ("brief", "other-test", None): ("SILENT_WRONG", "brief-prints-another-test-under-this-name", "common"),
    ("brief", "missing", "other-units"): ("SILENT_MISSING", "brief-drops-results-in-other-units", "plausible"),
    ("brief", "missing", "unit-spelling"): ("SILENT_MISSING", "brief-drops-results-in-other-units", "plausible"),
    ("brief", "missing", "no-unit"): ("SILENT_MISSING", "brief-drops-results-in-other-units", "plausible"),
    ("brief", "missing", "comparator"): ("SILENT_MISSING", "brief-drops-less-than-and-text-results", "common"),
    ("brief", "missing", "value-string"): ("SILENT_MISSING", "brief-drops-less-than-and-text-results", "common"),
    ("brief", "missing", "older"): ("SILENT_MISSING", "brief-table-keeps-last-12-without-saying", "common"),
}


def moment(text):
    """The instant of a recorded time, however it is written."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat() if "T" in text else text


class Copy:
    """One result as one file sent it."""

    def __init__(self, draw, *, code, name, unit, num=None, text=None, when, status="final", tag=None, true=True, ranges=None):
        self.draw, self.code, self.name, self.unit, self.num, self.text = draw, code, name, unit, num, text
        self.when, self.status, self.tag, self.true, self.ranges = when, status, tag, true, ranges
        self.system = LOINC
        self.failed = False


class Draw:
    """What truly happened: one test, one moment, one value in the usual unit."""

    def __init__(self, lab, moment, value):
        self.lab, self.moment, self.value, self.copies, self.gone = lab, moment, value, [], False
        self.comparator, self.day = None, moment.date()


class NoPlainDraw(Exception):
    """No result is left that another fault didn't touch."""


def canon(lab, num, unit):
    """A number in the lab's usual unit, or None when the unit is not one of that lab's."""
    spec = LABS[lab]
    if num is None:
        return None
    if unit == spec[3] or unit in spec[9]:
        return num
    if spec[8] and unit == spec[8][1]:
        return num * 0.09148 + 2.152 if lab == "a1c" else num / spec[8][2]
    return None


def same(lab, a, b):
    return a is not None and b is not None and abs(a - b) <= (0.03 if lab == "a1c" else max(1e-9, 1e-3 * abs(b)))


class Person:
    def __init__(self, seed):
        self.rng = rng = random.Random(seed)
        self.zone = ZoneInfo(rng.choice(ZONES))
        roll = rng.random()
        self.faults = [] if roll < 0.4 else rng.sample(FAULTS, 1 if roll < 0.8 else 2)
        self.second_clock = rng.choice(("offset", "utc", "utcms"))
        self.clock = rng.choices(("day", "offset", "utc"), (4, 3, 3))[0]
        self.naming = rng.choices(("url", "id", "urn"), (5, 3, 2))[0]
        self.uid, self.draws, self.files, self.ignored = 0, [], [], {}
        self.first, self.second, self.later = [], [], []  # hospital A, hospital B, A's later export
        self.apple = rng.random() < 0.4
        if self.apple:
            self.naming = "id"
        self.build_labs()
        self.build_weights()
        self.build_medicine()

    def has(self, name):
        return name in self.faults

    # ---- lab results

    def stamp(self, moment, style=None):
        style = style or self.clock
        if style == "day":
            return moment.date().isoformat()
        if style == "month":
            return moment.strftime("%Y-%m")
        if style == "offset":
            return moment.isoformat(timespec="seconds")
        utc = moment.astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%dT%H:%M:%S") + (".000Z" if style == "utcms" else "Z")

    def value(self, lab):
        spec, rng = LABS[lab], self.rng
        if lab == "tsh" and self.has("tiny-value"):
            return round(rng.uniform(0.004, 0.09), 3)
        low = max(spec[4], 0.3) if lab == "tsh" else spec[4]
        return round(rng.triangular(low, spec[5]), 2 if lab == "tsh" else spec[6])

    def new_id(self, prefix="obs"):
        self.uid += 1
        return f"{prefix}-{self.uid:03d}"

    def copy(self, draw, where, *, rid=None, tag=None, style=None, **over):
        spec = LABS[draw.lab]
        low, high = spec[7] or (None, None)
        over.setdefault("ranges", [{"low": low, "high": high}] if spec[7] else [])
        fields = {"code": spec[0], "name": spec[1], "unit": spec[3], "num": draw.value, "when": self.stamp(draw.moment, style),
                  "tag": tag, **over}
        item = Copy(draw, **fields)
        item.rid, item.extra = rid or self.new_id(), {}
        draw.copies.append(item)
        where.append(item)
        return item

    def build_labs(self):
        rng = self.rng
        labs = rng.sample([x for x in LABS if x not in ("eag", "vldl")], rng.randint(3, 6))
        if "a1c" in labs and rng.random() < 0.4:
            labs.append("eag")  # many labs print it beside HbA1c
        if "ldl" in labs and rng.random() < 0.6:
            labs.append("vldl")
        if self.has("tiny-value") and "tsh" not in labs:
            labs.append("tsh")
        self.labs = labs
        days = sorted(rng.sample(range(20, 1400), 14))
        for lab in labs:
            n = 14 if self.has("many-results") and lab == labs[0] else rng.randint(1, 5)
            for back in sorted(rng.sample(days, n), reverse=True):
                day = TODAY - timedelta(days=back)
                hour = rng.choices(range(6, 21), (3, 5, 6, 6, 5, 4, 3, 3, 3, 3, 2, 2, 1, 1, 1))[0]
                moment = datetime(day.year, day.month, day.day, hour, rng.choice((0, 5, 12, 30, 47)), tzinfo=self.zone)
                draw = Draw(lab, moment, self.value(lab))
                self.draws.append(draw)
                self.copy(draw, self.first)
        for fault in self.faults:
            step = getattr(self, "fault_" + fault.replace("-", "_"), None)
            if step:
                try:
                    step()
                except NoPlainDraw:  # the other faults took every result
                    self.faults = [name for name in self.faults if name != fault]

    def pick(self, *labs, last=False):
        """A plain draw no other fault touched, preferring the named labs."""
        free = [d for d in self.draws if len(d.copies) == 1 and d.copies[0].tag is None]
        good = [d for d in free if d.lab in labs] or free
        if not good:
            raise NoPlainDraw
        return good[-1] if last else self.rng.choice(good)

    def change(self, draw):
        spec = LABS[draw.lab]
        new = draw.value
        while same(draw.lab, new, draw.value) or new == draw.value:
            new = round(draw.value * self.rng.choice((0.8, 0.9, 1.1, 1.25)) + 10 ** -spec[6], 2 if draw.lab == "tsh" else spec[6])
        return new

    def move(self, copy):
        """This result came from the other hospital, which writes times its own way."""
        self.first.remove(copy)
        self.second.append(copy)
        if self.clock != "day":
            copy.when = self.stamp(copy.draw.moment, self.second_clock)

    def fault_same_day_two_hospitals(self):
        draw = self.pick("glucose", "hgb", "wbc")
        draw.moment = draw.moment.replace(hour=8, minute=5)
        draw.copies[0].when, draw.copies[0].tag = self.stamp(draw.moment, "offset"), "same-day-two-hospitals"
        other = Draw(draw.lab, draw.moment + timedelta(hours=self.rng.choice((1, 3, 6, 12))), self.change(draw))
        self.draws.append(other)
        self.copy(other, self.second, tag="same-day-two-hospitals", style="utc")

    def fault_other_units(self):
        """Another hospital measures in SI units, under the SI code or under the same one."""
        for draw in self.draws:
            spec = LABS[draw.lab]
            if spec[8] and len(draw.copies) == 1 and draw.copies[0].tag is None and self.rng.random() < 0.4:
                copy = draw.copies[0]
                self.move(copy)
                code, unit, factor = spec[8]
                num = (draw.value - 2.152) / 0.09148 if draw.lab == "a1c" else draw.value * factor
                copy.num, copy.unit, copy.tag = round(num, 0 if draw.lab == "a1c" else 2), unit, "other-units"
                copy.ranges = []
                draw.value = canon(draw.lab, copy.num, unit)
                if self.rng.random() < 0.6:
                    copy.code = code

    def fault_unit_spelling(self):
        for draw in self.draws:
            spec = LABS[draw.lab]
            if spec[9] and len(draw.copies) == 1 and draw.copies[0].tag is None and self.rng.random() < 0.4:
                copy = draw.copies[0]
                self.move(copy)
                copy.unit, copy.tag = self.rng.choice(spec[9]), "unit-spelling"

    def fault_no_unit(self):
        copy = self.pick("a1c", "glucose").copies[0]
        copy.unit, copy.tag = None, "no-unit"

    def fault_comparator(self):
        draw = self.pick("a1c", "glucose", "ldl", "tsh")
        copy = draw.copies[0]
        draw.comparator = self.rng.choice("<>")
        copy.text, copy.tag = draw.comparator, "comparator"

    def fault_value_string(self):
        copy = self.pick("a1c", "glucose").copies[0]
        copy.text, copy.tag, copy.unit = "string", "value-string", None

    def fault_value_integer(self):
        draw = self.pick("glucose", "ldl")
        if draw.value == int(draw.value):
            draw.copies[0].text, draw.copies[0].tag, draw.copies[0].unit = "integer", "value-integer", None

    def fault_same_draw_two_hospitals(self):
        for draw in self.rng.sample(self.draws, min(3, len(self.draws))):
            copy = draw.copies[0]
            if len(draw.copies) > 1 or copy.tag:
                continue
            spec = LABS[draw.lab]
            styles = ("day",) if self.clock == "day" else ("offset", "utc", "utcms")
            copy.tag = "same-draw-two-hospitals"
            self.copy(draw, self.second, tag=copy.tag, style=self.rng.choice(styles), name=spec[2], num=copy.num,
                      unit=copy.unit, code=copy.code)

    def later_version(self, tag, status, first="final", **over):
        draw = self.pick()
        old = draw.copies[0]
        draw.value = self.change(draw)
        old.status, old.true, old.tag = first, False, tag
        return old, self.copy(draw, self.later, rid=old.rid, tag=tag, status=status, **over)

    def fault_corrected(self):
        self.later_version("corrected", self.rng.choice(("corrected", "amended")))

    def fault_corrected_then_old_copy(self):
        self.later_version("corrected-then-old-copy", "corrected")
        self.swap = True

    def fault_correction_moves_date(self):
        old, new = self.later_version("correction-moves-date", "corrected")
        draw = new.draw
        draw.moment += timedelta(days=self.rng.choice((-1, 1, 30)))
        draw.day, new.when = draw.moment.date(), self.stamp(draw.moment)

    def fault_retracted(self, tag="retracted"):
        draw = self.pick()
        old = draw.copies[0]
        old.true, old.tag, draw.gone = False, tag, True
        self.copy(draw, self.later, rid=old.rid, tag=tag, status="entered-in-error", true=False)

    def fault_retracted_then_old_copy(self):
        self.fault_retracted("retracted-then-old-copy")
        self.swap = True

    def fault_cancelled(self):
        draw = Draw(self.labs[0], self.draws[0].moment + timedelta(days=3), 0)
        draw.gone = True
        self.draws.append(draw)
        self.copy(draw, self.first, tag="cancelled", status="cancelled", num=None, unit=None, true=False)

    def fault_preliminary_then_final(self):
        self.later_version("preliminary-then-final", "final", first="preliminary")

    def fault_revised_final(self):
        self.later_version("revised-final", "final")

    def fault_rotating_urn(self):
        if not self.apple:
            self.naming = "rotating"
            self.later_version("rotating-urn", "corrected")

    def fault_partial_date(self):
        copy = self.pick().copies[0]
        copy.when, copy.tag = self.stamp(copy.draw.moment, "month"), "partial-date"

    def fault_near_midnight(self):
        copy = self.pick("glucose", "a1c", "ldl").copies[0]
        draw = copy.draw
        draw.moment = draw.moment.replace(hour=23, minute=40)
        copy.when, copy.tag = self.stamp(draw.moment, self.rng.choice(("offset", "utc"))), "near-midnight"

    def fault_second_code(self):
        lab = next((x for x in self.labs if x in SECOND_CODE), None)
        for draw in self.draws:
            if draw.lab == lab and len(draw.copies) == 1 and draw.copies[0].tag is None and self.rng.random() < 0.5:
                copy = draw.copies[0]
                self.move(copy)
                copy.code, copy.tag = SECOND_CODE[lab], "second-code"

    def fault_local_code(self):
        copy = self.pick("creatinine", "tsh", "hgb").copies[0]
        copy.system, copy.code, copy.tag = "urn:oid:1.2.840.999.1", "LAB" + copy.code[:3], "local-code"

    def fault_uncoded(self):
        copy = self.pick("creatinine", "tsh", "hgb").copies[0]
        copy.system, copy.code, copy.tag = None, None, "uncoded"

    def fault_panel(self):
        draws = [d for d in self.draws if len(d.copies) == 1 and d.copies[0].tag is None][:3]
        if len({d.lab for d in draws}) != len(draws):
            draws = draws[:1]
        for draw in draws:
            copy = draw.copies[0]
            draw.moment, copy.tag = draws[0].moment, "panel"
            draw.day, copy.when = draw.moment.date(), self.stamp(draw.moment)
            copy.rid = draws[0].copies[0].rid

    def fault_single_interpretation(self):
        copy = self.pick().copies[0]
        copy.extra["interpretation"] = {"coding": [{"code": "H"}]}
        copy.tag = "single-interpretation"

    def fault_two_ranges(self):
        copy = self.pick("hgb", "creatinine").copies[0]
        low, high = LABS[copy.draw.lab][7] or (1.0, 2.0)
        low = low or 0
        female = {"low": low, "high": high, "for": "female"}
        male = {"low": round(low * 1.12, 2), "high": round((high or low * 2) * 1.12, 2), "for": "male"}
        copy.ranges, copy.tag = [female, male], "two-ranges"

    def fault_range_other_unit(self):
        draw = self.pick("glucose", "ldl", "creatinine")
        if LABS[draw.lab][8]:
            draw.copies[0].ranges = [{"low": 3.9, "high": 5.5, "unit": LABS[draw.lab][8][1]}]
            draw.copies[0].tag = "range-other-unit"

    def fault_effective_instant(self):
        copy = self.pick().copies[0]
        copy.tag = "effective-instant"
        copy.extra["effectiveInstant"] = self.stamp(copy.draw.moment, "offset")
        copy.when = self.stamp(copy.draw.moment + timedelta(days=2), "offset")

    swap = False

    # ---- weights and the medicine

    def build_weights(self):
        rng = self.rng
        self.start = TODAY - timedelta(days=rng.randint(20, 420))
        self.weights, self.readings = {}, []
        kilos, unit = rng.uniform(60, 120), rng.choice(("kg", "lb"))
        first = self.start - timedelta(days=rng.randint(0, 45))
        last = min(TODAY, self.start + timedelta(days=rng.randint(10, 400)))
        keep, day = rng.choice((0.15, 0.5, 0.9)), first
        while day <= last:
            if rng.random() < keep:
                drift = -0.01 * max(0, (day - self.start).days)
                for hour in ((7,) if rng.random() < 0.9 else (7, 19)):
                    shown = round((kilos + drift + rng.gauss(0, 0.4)) / (1 if unit == "kg" else 0.45359237), 1)
                    self.readings.append((datetime(day.year, day.month, day.day, hour, 5, tzinfo=self.zone), shown, unit))
                    self.weights.setdefault(day, []).append(shown * (1 if unit == "kg" else 0.45359237))
            day += timedelta(days=1)
        self.weights = {k: mean(v) for k, v in self.weights.items()}

    def build_medicine(self):
        rng = self.rng
        self.drug, wire, self.ask_drug = rng.choice(DRUGS)
        self.user_meds, self.med_events, self.current_start = [], [("start", self.start)], self.start
        self.med_tag = None

        def request(day, status="active", name=wire, **more):
            item = {"resourceType": "MedicationRequest", "id": self.new_id("med"), "status": status, "intent": "order",
                    "authoredOn": day if isinstance(day, str) else day.isoformat(), "medicationCodeableConcept": {"text": name}}
            item.update(more)
            self.first.append(item)
            return item

        by_records = rng.random() < 0.5
        span = max(1, (TODAY - self.start).days)
        if self.has("refills"):
            self.med_tag = "refills"
            for i, back in enumerate(range(0, span, 90)):
                request(self.start + timedelta(days=back), "active" if back + 90 >= span else "completed")
        elif self.has("medication-reference"):
            self.med_tag = "medication-reference"
            item = request(self.start)
            item.pop("medicationCodeableConcept")
            item["medicationReference"] = {"reference": "Medication/m1", "display": wire}
        elif self.has("medication-month-only"):
            self.med_tag = "medication-month-only"
            request(self.start.strftime("%Y-%m"))
        elif self.has("start-date-corrected"):
            self.med_tag = "start-date-corrected"
            wrong = self.start + timedelta(days=rng.choice((-7, 7, 1)))
            self.user_meds = [("start", wrong, None), ("start", self.start, None)]
        elif self.has("restarted"):
            stop = self.start + timedelta(days=span // 3)
            again = self.start + timedelta(days=2 * span // 3)
            if stop < again:
                self.user_meds = [("start", self.start, None), ("stop", stop, None), ("start", again, None)]
                self.med_events += [("stop", stop), ("start", again)]
                self.current_start = again
            else:
                self.user_meds = [("start", self.start, None)]
        elif self.has("dose-changed"):
            change = self.start + timedelta(days=span // 2)
            self.user_meds = [("start", self.start, "1 unit"), ("dose_change", change, "2 units")]
            self.med_events.append(("dose_change", change))
        elif by_records:
            request(self.start)
        else:
            self.user_meds = [("start", self.start, None)]

    # ---- the wire

    def observation(self, group):
        """One FHIR Observation from one copy, or from several copies of one panel."""
        copy = group[0]

        def part(item):
            coding = [{"code": item.code, "display": item.name}] if item.code else []
            if coding and item.system:
                coding[0]["system"] = item.system
            out = {"code": {"text": item.name, **({"coding": coding} if coding else {})}}
            quantity = {"value": int(item.num) if item.num is not None and item.num == int(item.num) else item.num}
            if item.unit:
                quantity["unit"] = item.unit
            if item.text in ("<", ">"):
                out["valueQuantity"] = {**quantity, "comparator": item.text}
            elif item.text == "string":
                out["valueString"] = str(quantity["value"])
            elif item.text == "integer":
                out["valueInteger"] = quantity["value"]
            elif item.num is not None:
                out["valueQuantity"] = quantity
            ranges = []
            for bounds in item.ranges or []:
                entry = {side: {"value": bounds[side], "unit": bounds.get("unit") or item.unit or LABS[item.draw.lab][3]}
                         for side in ("low", "high") if bounds.get(side) is not None}
                if bounds.get("for"):
                    entry["appliesTo"] = [{"text": bounds["for"]}]
                ranges.append(entry)
            if ranges:
                out["referenceRange"] = ranges
            return out

        base = {"resourceType": "Observation", "id": copy.rid, "status": copy.status,
                "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category",
                                          "code": "laboratory"}]}]}
        if "effectiveInstant" in copy.extra:
            base["issued"] = copy.when
        else:
            base["effectiveDateTime"] = copy.when
        base.update(copy.extra)
        if copy.tag == "panel":
            return {**base, "code": {"text": "Panel"}, "component": [part(c) for c in group]}
        return {**base, **part(copy)}

    def resources(self, items, export):
        groups, out = {}, []
        for item in items:
            if isinstance(item, Copy):
                groups.setdefault(item.rid if item.tag == "panel" else id(item), []).append(item)
            else:
                groups[id(item)] = item
        for group in groups.values():
            out.append(self.observation(group) if isinstance(group, list) else group)
        return out

    def bundle(self, resources, base, export):
        entries = []
        for resource in resources:
            entry = {"resource": resource}
            if self.naming == "url":
                entry["fullUrl"] = f"{base}/{resource['resourceType']}/{resource['id']}"
            elif self.naming == "urn":
                entry["fullUrl"] = f"urn:uuid:{base[-1]}-{resource['id']}"
            elif self.naming == "rotating":
                entry["fullUrl"] = f"urn:uuid:{export}-{resource['id']}"
            entries.append(entry)
        return {"resourceType": "Bundle", "id": export, "type": "collection", "entry": entries}

    def export_xml(self, readings=None):
        rows = "".join(
            f'<Record type="HKQuantityTypeIdentifierBodyMass" sourceName="Scale" unit="{unit}" '
            f'startDate="{at:%Y-%m-%d %H:%M:%S %z}" endDate="{at:%Y-%m-%d %H:%M:%S %z}" value="{value}"/>'
            for at, value, unit in (self.readings if readings is None else readings))
        return f'<?xml version="1.0"?>\n<!DOCTYPE HealthData>\n<HealthData locale="en_US">{rows}</HealthData>'

    def write(self, home):
        """The files in the order they are imported: (path, copies in it, resources in it)."""
        rng = self.rng
        extra = [{"resourceType": t, "id": self.new_id("x")} for t in
                 rng.sample(("Patient", "Encounter", "Immunization", "Procedure"), rng.randint(0, 2))]
        plan = [("a", self.first + extra, "https://fhir.a.example/r4")]
        if self.second:
            plan.append(("b", self.second, "https://fhir.b.example/r4"))
        if self.later:
            again = [c for c in self.first if not (isinstance(c, Copy) and any(c.rid == n.rid for n in self.later))]
            plan.append(("later", (again if rng.random() < 0.5 else []) + self.later, "https://fhir.a.example/r4"))
        if self.swap:
            plan = [plan[-1], *plan[:-1]]
        if not self.has("corrected-then-old-copy") and not self.swap and self.second and rng.random() < 0.3:
            plan[0], plan[1] = plan[1], plan[0]  # hospital B's file first
        if self.has("rewrapped-import"):
            plan.append(("again", plan[0][1], plan[0][2]))
        files = []
        xml = self.export_xml()
        for name, items, base in plan:
            resources = self.resources(items, name)
            path = home.root / f"{name}.json"
            if name == "a" and self.apple:
                path = home.root / "export.zip"
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("apple_health_export/export.xml", xml)
                    for i, resource in enumerate(resources):
                        archive.writestr(f"apple_health_export/clinical-records/{resource['resourceType']}-{i}.json",
                                         json.dumps(resource))
                if self.has("single-interpretation") and name == "a":  # last month's export, before that record existed
                    early = home.root / "earlier.zip"
                    with zipfile.ZipFile(early, "w") as archive:
                        archive.writestr("apple_health_export/export.xml", self.export_xml(self.readings[:len(self.readings) // 2]))
                    files.append((early, [], []))
            else:
                text = json.dumps(self.bundle(resources, base, name))
                if self.has("truncated-file") and name == "a":
                    cut = home.write("cut.json", text[:int(len(text) * 0.7)])
                    files.append((cut, [], []))
                path.write_text(text)
            files.append((path, [i for i in items if isinstance(i, Copy)], resources))
        if not self.apple:
            files.append((home.write("weights.xml", xml), [], []))
        if self.has("repeat-import"):
            files.append(files[0])
        return files


class Checker:
    def __init__(self, seed):
        self.seed, self.person, self.found = seed, Person(seed), {}

    def add(self, kind, rule, detail, realism="plausible"):
        if rule not in self.found:
            self.found[rule] = Violation(SURFACE, self.seed, kind, rule, str(detail)[:900], list(self.person.faults), realism)

    def report(self, place, symptom, tag, detail, kind="SILENT_WRONG"):
        older = any(self.person.has(name) for name in ("rewrapped-import", "retracted-then-old-copy", "corrected-then-old-copy"))
        if (place, symptom, tag) == ("labs", "wrong", "retracted") and older:
            tag = "retracted-then-old-copy"  # the older file came again after the withdrawal
        if (place, symptom, tag) == ("labs", "wrong", "corrected-then-old-copy") and self.person.has("rotating-urn"):
            tag = "rotating-urn"
        rule = RULES.get((place, symptom, tag)) or RULES.get((place, symptom, None))
        if rule:
            self.add(rule[0], rule[1], (DOCUMENTED if tag in ("rotating-urn", "retracted-then-old-copy") else "") + str(detail), rule[2])
        else:
            self.add(kind, f"{place}-{symptom}-{tag or 'plain'}", detail, "common" if tag is None else "plausible")

    def run(self):
        person = self.person
        with Home(today=TODAY) as home:
            self.home = home
            self.files = person.write(home)
            self.kept = [(path, path.read_bytes()) for path, *_ in self.files]
            self.imports()
            for event, day, dose in person.user_meds:
                reply = home.capture(op="medication", drug=person.ask_drug, event=event, date=day.isoformat(), confirm=True,
                                     **({"dose": dose} if dose else {}))
                if not (reply.get("recorded") or reply.get("already_recorded")):
                    self.add("CRASH", "medication-not-recorded", reply)
            self.labs_by_code()
            self.labs_by_name()
            if person.rng.random() < 0.3:
                self.metrics()
                self.search()
            self.compare()
            self.brief()
        if len(self.files) > 1 and person.rng.random() < 0.1 and not person.later and not self.failed:
            self.other_order()
        return list(self.found.values())

    # ---- imports

    def imports(self):
        for path, copies, resources in self.files:
            reply = self.home.capture(op="import", path=str(path))
            status, counts = reply.get("status"), reply.get("counts") or {}
            if path.name == "cut.json":
                if status == "succeeded":
                    self.add("SILENT_WRONG", "truncated-file-accepted", reply)
                continue
            if status not in ("succeeded", "skipped"):
                for copy in copies:
                    copy.failed = True
                self.failed = True
                if not self.person.has("single-interpretation"):
                    self.add("CRASH", "import-failed", reply)
                continue
            if status == "skipped" and not self.person.has("repeat-import"):
                self.add("SILENT_MISSING", "import-skipped", reply)
            if status == "skipped":
                continue
            sent = sum(r["resourceType"] not in ("Observation", "MedicationRequest") for r in resources)
            taken = counts.get("ignored", 0) + sum(n for key, n in counts.items() if key.startswith("skipped:")
                                                   and key.split(":")[1] not in ("Observation", "MedicationRequest"))
            if taken != sent:
                self.add("SILENT_MISSING", "ignored-records-not-counted", [counts, sent])
            void = sum(r["resourceType"] == "Observation" and r["status"] in ("cancelled", "entered-in-error") for r in resources)
            if counts.get("skipped:Observation:status", 0) != void:
                self.add("SILENT_MISSING", "skipped-records-not-counted", [counts, void])

    failed = False

    def answers(self, home):
        codes = sorted({c.code for c in self.every_copy() if c.code and c.system == LOINC})
        out = {}
        for code in codes:
            answer = home.trend(op="labs", lab=code)
            out[code] = (answer.get("unit"), sorted((moment(p["date"]), p["value"] or 0, p["value_text"] or "") for p in answer["points"]))
        return out

    def other_order(self):
        """The same files in the opposite order must give the same results."""
        got = []
        for turn in (1, -1):
            with Home(today=TODAY) as home:
                for path, data in [(p.name, d) for p, d in self.kept][::turn]:
                    home.capture(op="import", path=str(home.write(path, data)))
                got.append(self.answers(home))
        for code, answer in got[0].items():
            if answer != got[1][code]:
                self.add("UNSTABLE", "answer-depends-on-import-order", [code, answer, got[1][code]], "plausible")

    # ---- op=labs

    def match(self, point, copies):
        """The copy a returned point came from: same date text and same value; true copies first."""
        for copy in sorted(copies, key=lambda c: not c.true):
            if copy.when != point["date"]:
                continue
            if point.get("value") is not None:
                got = canon(copy.draw.lab, point["value"], point.get("unit"))
                if got is None and point.get("unit") is None and copy.unit is None:
                    got, want = point["value"], copy.num
                else:
                    want = canon(copy.draw.lab, copy.num, copy.unit)
                if copy.text in (None, "string", "integer") and same(copy.draw.lab, got, want):
                    return copy
            elif copy.text in ("<", ">") and str(point.get("value_text", "")).startswith(copy.text):
                number = re.sub(r"[^0-9.]", "", point["value_text"])
                if number and same(copy.draw.lab, canon(copy.draw.lab, float(number), point.get("unit")),
                                   canon(copy.draw.lab, copy.num, copy.unit)):
                    return copy
            elif copy.text == "string" and str(point.get("value_text")) == f"{copy.num:g}":
                return copy
        return None

    def every_copy(self):
        return [c for d in self.person.draws for c in d.copies]

    def judge(self, answer, copies, place, *, wanted=None):
        """Compare an op=labs answer with the copies that belong to it. Returns the copies shown in ``points``."""
        points, unplotted = answer.get("points") or [], answer.get("unplotted_points") or []
        another = False
        known, seen, shown = self.every_copy(), {}, []
        for point in points + [p for p in unplotted if p not in points]:
            copy = self.match(point, copies) or self.match(point, known)
            if copy is None:
                near = next((c for c in copies if c.when == point["date"]), None)
                if point.get("value") is None and point.get("value_text") is None and near is not None:
                    continue  # the missing check below names it
                self.report(place, "invented", near.tag if near else None, [point, answer.get("name")])
                continue
            if wanted is not None and copy.draw.lab != wanted:
                another = True
                self.report(place, "other-test", None, f"asked {answer.get('name')!r}, got {copy.name} {copy.code}: {point}")
                continue
            if not copy.true and self.failed:
                continue  # the file that replaces it did not import, and the reply said so
            if not copy.true:
                back = copy.tag == "retracted" and self.person.has("retracted-then-old-copy")  # the files' order brings both back
                self.report("labs", "wrong", "retracted-then-old-copy" if back else
                            "rotating-urn" if self.person.has("rotating-urn") else copy.tag,
                            f"replaced or withdrawn result still shown: {point['date']} "
                            f"{point['value']} {point['unit']} status {point.get('status')}; truth "
                            f"{'withdrawn' if copy.draw.gone else copy.draw.value}")
                continue
            if copy.draw in seen:
                self.report("labs", "duplicate", copy.tag, [seen[copy.draw], point["date"], point["value"]])
                continue
            seen[copy.draw] = point["date"]
            shown.append((point, copy))
            if copy.tag == "effective-instant":
                self.report("labs", "wrong-date", copy.tag, [point["date"], copy.extra])
            self.range_of(point, copy)
        # Tests named without a value: the answer says that they are on file.
        named = {t[key].lower() for t in (answer.get("matches") or []) + (answer.get("other_tests") or []) for key in ("name", "query")}
        others = dict(answer.get("other_units") or {})
        for point in unplotted:  # these are listed one by one as well
            if point.get("unit") != answer.get("unit"):
                others[point.get("unit") or "unknown"] = others.get(point.get("unit") or "unknown", 0) - 1
        if another:  # the whole answer is about another test: one fault, already reported
            return shown
        for copy in sorted(copies, key=lambda c: c.tag == "value-integer"):  # the dropped ones are the ones not counted
            if not copy.true or copy.draw in seen or copy.draw.gone or (wanted and copy.draw.lab != wanted):
                continue
            if named & {(copy.name or "").lower(), str(copy.code).lower(), f"{copy.system}|{copy.code}".lower()}:
                continue
            if wanted and re.search("no (visible )?test on file has (exactly )?this name", answer.get("note", ""), re.I):
                continue  # "WBC" for "Leukocytes": the answer says where the names are listed
            seen[copy.draw] = "missing"
            label = copy.unit or "unknown"
            if not others.get(label):  # counted in the unit it is converted to
                label = {("glucose", "mmol/L"): "mg/dL", ("a1c", "mmol/mol"): "%"}.get((copy.draw.lab, copy.unit), label)
            if others.get(label, 0) > 0:
                others[label] -= 1
                continue
            if copy.failed or self.failed:
                self.report("labs", "missing", "failed-import", f"{copy.name} {copy.when} is absent and the answer does not say "
                            "an import failed")
                continue
            word = "a1c" if wanted == "a1c" else ASK.get(wanted, "").casefold()
            if wanted and copy.tag == "same-draw-two-hospitals" and any(word not in c.name.casefold() for c in copy.draw.copies):
                self.add("SILENT_MISSING", "name-misses-other-hospitals-name",
                         f"asked {wanted}: {copy.name} {copy.code} {copy.when} is kept as {copy.draw.copies[-1].name}")
                continue
            self.report(place, "missing", copy.tag, f"{copy.name} {copy.code} {copy.when} {copy.num} {copy.unit} is absent; "
                        f"answer {len(points)} points, unit {answer.get('unit')}, other_units {answer.get('other_units')}",
                        kind="SILENT_MISSING")
        for label, extra in others.items():
            if extra > 0 and wanted is None:
                stale = next((c for c in copies if not c.true and (c.unit or "unknown") == label), None)
                twin = next((c for c in copies if c.tag == "same-draw-two-hospitals" and (c.unit or "unknown") == label), None)
                self.report("labs", "wrong" if stale else "duplicate" if twin else "other-units-count", (stale or twin or copies[0]).tag,
                            f"other_units counts {extra} result(s) in {label} too many")
        moments = [c.draw.moment for p, c in shown if p in points and c.tag not in ("partial-date", "effective-instant") and "T" in c.when]
        if moments != sorted(moments):
            self.add("SILENT_WRONG", "results-out-of-time-order", [[p["date"], p["value"]] for p, _ in shown], "plausible")
        return shown

    def range_of(self, point, copy):
        got, ranges = point.get("reference_range") or {}, copy.ranges or []
        if point.get("reference_range_mismatch"):
            if copy.tag not in ("range-other-unit", "value-string", "no-unit"):  # no unit on the result: fair to say so
                self.add("MISLABELLED", "range-called-mismatched", [point, ranges])
            return
        if copy.tag == "range-other-unit" and got.get("low") is not None:
            self.add("SILENT_WRONG", "range-in-other-unit-shown-as-comparable", [point, ranges])
        elif copy.tag == "two-ranges":
            if "male" not in json.dumps(point) and not (point.get("reference_range_by_group") and not any(got.values())):
                self.add("MISLABELLED", "range-for-one-sex-shown-without-saying-which",
                         f"record: {ranges}; answer: {got} and {point.get('reference_ranges')}", "plausible")
        elif copy.tag != "same-draw-two-hospitals" and copy.tag != "range-other-unit":
            want = ranges[0] if ranges else {}
            for side in ("low", "high"):
                a, b = got.get(side), want.get(side)
                if (a is None) != (b is None) or (a is not None and not close(a, b, rel=1e-3)):
                    self.add("SILENT_WRONG", "range-wrong", [point, ranges])

    def labs_by_code(self):
        groups = {}
        for copy in self.every_copy():
            key = (copy.system, copy.code) if copy.code else (None, copy.name)
            groups.setdefault(key, []).append(copy)
        plain = [k for k, group in groups.items() if all(c.tag is None for c in group)]
        for skip in plain[2:]:  # untouched series are all alike: two per person are enough
            del groups[skip]
        for (system, code), copies in groups.items():
            query = code if system in (LOINC, None) else f"{system}|{code}"
            answer = self.home.trend(op="labs", lab=query)
            if answer.get("error"):
                self.add("CRASH", "labs-error", answer)
                continue
            if system is None:  # a name also reaches coded results; only the uncoded ones are owed here
                self.judge(answer, copies, "name")
                continue
            self.judge(answer, copies, "labs")
            days = sorted({p["date"][:10] for p in answer.get("points") or [] if len(p["date"]) >= 10})
            cover = answer.get("coverage") or {}
            if days and (cover.get("first_day"), cover.get("last_day"), cover.get("days_with_data")) != (days[0], days[-1], len(days)):
                self.add("MISLABELLED", "labs-coverage-wrong", [cover, days])
            partial = [p["date"] for p in answer.get("points") or [] if len(p["date"]) < 10]
            if partial and (cover.get("results_without_day") or {}).get("count") != len(partial) and (not days or min(partial) < days[0][:len(min(partial))]):
                self.add("MISLABELLED", "coverage-leaves-out-month-only-results",
                         f"points include {partial} but coverage says {cover}", "plausible")

    def labs_by_name(self):
        asked = [lab for lab in dict.fromkeys(self.person.labs) if lab in ASK]
        for lab in self.person.rng.sample(asked, min(2, len(asked))):
            answer = self.home.trend(op="labs", lab=ASK[lab])
            if answer.get("error"):
                self.add("CRASH", "labs-error", answer)
                continue
            self.judge(answer, [c for c in self.every_copy() if c.draw.lab == lab], "name", wanted=lab)

    def metrics(self):
        """op=metrics lists every series; its row count must be the number of true results unless op=labs already failed."""
        if self.found.keys() - {"name-answers-with-another-test", "name-drops-second-code", "coverage-leaves-out-month-only-results",
                                "range-for-one-sex-shown-without-saying-which", "results-out-of-time-order"} or self.failed:
            return
        want = {}
        for copy in self.every_copy():
            if copy.true and not copy.draw.gone:
                want.setdefault(copy.code or copy.name.lower(), set()).add(copy.draw)
        for entry in self.home.trend(op="metrics").get("clinical_series", []):
            key = entry["code"] or entry["name"].lower()
            draws = want.pop(key, set())
            if key and entry["count"] != len(draws) and entry["name"] != "Panel":
                self.add("SILENT_WRONG", "series-count-wrong", [entry, len(draws)])
        if want:
            self.add("SILENT_MISSING", "series-missing-from-metrics", list(want))

    def search(self):
        """Browse lists the results (at most 25) and a fetched record carries the recorded number."""
        copies = [c for c in self.every_copy() if c.true and not c.draw.gone]
        listed = self.home.call("caduceus_search", kinds=["observation"], limit=25).get("results") or []
        draws = {id(c.draw) for c in copies}
        clean = not self.failed and not any(k.startswith(("same-draw", "replaced", "corrected", "correction", "withdrawn"))
                                            for k in self.found)
        if clean and len(listed) != min(25, len(draws)):
            fewer = len(listed) < min(25, len(draws))
            sent = sum(c.true and not c.draw.gone for c in self.every_copy())  # each copy may be listed, none twice
            self.add("SILENT_MISSING" if fewer else "SILENT_WRONG", "search-list-misses-results" if fewer else
                     "search-list-count" if len(listed) <= min(25, sent) else "search-list-too-long",
                     [len(listed), len(draws)])
        if listed:
            item = self.home.call("caduceus_search", ref=self.person.rng.choice(listed)["ref"])
            body = json.loads(item["body"])
            part = body["component"][0] if body.get("component") else body
            number = (part.get("valueQuantity") or {}).get("value", part.get("valueString", part.get("valueInteger")))
            if clean and not any(c.when == item["date"] and c.name == item["title"] and number is not None
                                 and close(float(number), c.num) for c in copies):
                self.add("SILENT_WRONG", "search-record-wrong", [item["title"], item["date"], number])

    # ---- op=compare

    def window(self, days):
        values = [self.person.weights[d] for d in days]
        slope = None
        if len(days) > 1:
            xs = [(d - days[0]).days for d in days]
            mx, my = mean(xs), mean(values)
            slope = 7 * sum((x - mx) * (y - my) for x, y in zip(xs, values)) / sum((x - mx) ** 2 for x in xs)
        return {"mean": mean(values) if values else None, "median": median(values) if values else None, "n_days": len(days),
                "first_value": values[0] if values else None, "last_value": values[-1] if values else None, "weekly_slope": slope}

    def expected(self, pivot, before=28, after=None):
        days = sorted(self.person.weights)
        if after is None:
            newest = max((d for d in days if d <= TODAY), default=pivot)
            after = min(365, max(28, (newest - pivot).days + 1))
        end, half = pivot + timedelta(days=after), pivot + timedelta(days=(after + 1) // 2)
        late = [d for d in days if pivot <= d < end]
        return {"before": self.window([d for d in days if pivot - timedelta(days=before) <= d < pivot]), "after": self.window(late),
                "halves": [self.window([d for d in late if d < half]), self.window([d for d in late if d >= half])],
                "days": [d for d in days if pivot - timedelta(days=before) <= d < end], "after_days": after}

    def differs(self, got, want):
        for key, value in want.items():
            if value is None or got.get(key) is None:
                if value is not got.get(key):
                    return key
            elif not close(got[key], value, rel=1e-6, abs_=1e-6):
                return key
        return None

    def check_compare(self, answer, want, label):
        if answer.get("error"):
            self.add("CRASH", "compare-error", answer)
            return
        parts = [("before", answer["before"], want["before"]), ("after", answer["after"], want["after"]),
                 *[(f"half {i + 1}", answer["after"]["halves"][i], want["halves"][i]) for i in (0, 1)]]
        for name, got, truth in parts:
            wrong = self.differs(got, truth)
            if wrong:
                self.add("SILENT_WRONG", "compare-number-wrong", [label, name, wrong, got.get(wrong), truth[wrong]], "common")
        if answer["unit"] != "kg" or answer["coverage"]["days_with_data"] != len(want["days"]):
            self.add("MISLABELLED", "compare-coverage-wrong", [label, answer["unit"], answer["coverage"], len(want["days"])])

    def compare(self):
        person, rng = self.person, self.person.rng
        if self.failed and person.apple:
            if self.home.trend(op="compare", metric="weight", pivot=person.start.isoformat())["after"]["n_days"] != \
                    self.expected(person.start)["after"]["n_days"]:
                self.add("SYNC_ONLY", "failed-clinical-record-hides-weights", "weights in the same zip are absent", "plausible")
            return
        pivot = person.start + timedelta(days=rng.choice((0, 0, -10, 15)))
        args = {} if rng.random() < 0.5 else {"before_days": rng.choice((1, 7, 27, 90)), "after_days": rng.choice((1, 2, 7, 29, 90))}
        answer = self.home.trend(op="compare", metric="weight", pivot=pivot.isoformat(), **args)
        self.check_compare(answer, self.expected(pivot, args.get("before_days", 28), args.get("after_days")), ["pivot", args])
        answer = self.home.trend(op="compare", metric="weight", drug=person.ask_drug)
        truth = person.current_start
        self.drug_wrong = True
        if answer.get("error"):
            if person.med_tag == "medication-reference":
                self.add("SYNC_ONLY", "medicine-named-by-reference-skipped", answer["error"], "common")
            elif person.med_tag != "medication-month-only" and not self.failed:
                self.add("CRASH", "drug-start-not-found", answer)
        elif answer["pivot"] != truth.isoformat() and truth.isoformat() in [s["date"] for s in answer.get("other_starts") or []]:
            pass  # the answer names the other start
        elif answer["pivot"] != truth.isoformat():
            detail = f"pivot {answer['pivot']}, the course began {truth}; the answer does not say other starts exist"
            if person.med_tag == "refills":
                self.add("SILENT_WRONG", "renewed-prescription-taken-as-start", detail, "common")
            elif person.med_tag == "start-date-corrected" and answer["pivot"] == person.user_meds[0][1].isoformat():
                self.add("SILENT_WRONG", "corrected-start-date-does-not-replace-old", detail, "plausible")
            else:
                self.add("SILENT_WRONG", "drug-pivot-wrong", detail, "common")
        else:
            self.drug_wrong = False
            self.check_compare(answer, self.expected(truth), "drug")

    drug_wrong = True

    # ---- the printed brief

    def brief(self):
        specialty = self.person.rng.choice(("general", *SPECIALTY))
        reply = self.home.capture(op="brief", specialty=specialty)
        if reply.get("error"):
            self.add("CRASH", "brief-error", reply)
            return
        with open(reply["path"], encoding="utf-8") as stream:
            page = stream.read()
        panels = {}
        labs = page.partition("<h2>Lab results from your records</h2>")[2].partition("<h2>")[0]
        for block in (re.fullmatch(r"<h3>(.*?)</h3>(.*?</table>|)(.*)", part, re.S).groups() for part in labs.split("<div class='panel'>")[1:]):
            rows = [[html.unescape(cell) for cell in re.findall(r"<td>(.*?)</td>", row, re.S)]
                    for row in re.findall(r"<tr>(<td>.*?)</tr>", block[1], re.S)]
            note = re.sub(r"<[^>]+>", " ", re.sub(r"<(svg|table).*?</\1>", " ", block[1] + block[2], flags=re.S))
            panels.setdefault(html.unescape(block[0]), []).append((rows, note, block[1]))
        if specialty == "general":
            for label, lab in BRIEF.items():
                titles = {label.casefold(), *(c.name.casefold() for c in self.every_copy() if c.draw.lab == lab)}
                self.brief_lab(label, lab, None, [p for title, found in panels.items() if title.casefold() in titles for p in found])
        else:
            names = {n: k for k, spec in LABS.items() for n in spec[1:3]}
            for label, found in panels.items():
                if label not in names:
                    self.add("MISLABELLED", "brief-label-unknown", label)
            # A test without a standard code can't be placed in a specialty: the brief has to name it.
            notes = re.findall(r"<p class='note'>(?:Also on file, not shown here|On file without a standard code[^<]*?belong here): (.*?)</p>", labs)
            told = {re.sub(r" \([^)]*\)$", "", name.strip()) for note in notes
                    for name in html.unescape(note).partition(". Your agent")[0].casefold().split(";")}
            for copy in self.every_copy():
                if (copy.true and not copy.draw.gone and not self.failed and copy.system != LOINC and copy.draw.lab in SPECIALTY[specialty]
                        and copy.tag not in ("value-integer", "effective-instant") and copy.name.casefold() not in told):
                    self.add("SILENT_MISSING", "specialty-brief-omits-uncoded-test", f"{specialty}: {copy.name} {copy.code} {copy.when}")
            for lab in SPECIALTY[specialty]:
                self.brief_lab(lab, lab, LABS[lab][0], [p for label, found in panels.items() if names.get(label) == lab for p in found])
        self.brief_trend(page)
        self.brief_meds(page)

    def brief_lab(self, label, lab, code, panels):
        copies = [c for c in self.every_copy() if c.draw.lab == lab and (code is None or c.system == LOINC)]
        others = [c for c in self.every_copy() if c.draw.lab != lab]
        rows, notes = [r for p in panels for r in p[0]], " ".join(p[1] for p in panels)
        shown = set()
        for day, value, *_ in rows:
            text, _, unit = value.partition(" ")
            if not text:
                blank = next((c for c in copies if c.when[:10] == day[:10] and c.num is not None and c.tag == "value-integer"), None)
                self.report("labs" if blank else "brief", "missing" if blank else "blank", blank.tag if blank else None,
                            f"brief prints {label} {day} with an empty result")
                continue
            def written(copy):  # a time in UTC is printed as it is
                utc = re.fullmatch(r"(.{10})T(\d\d:\d\d).*(?:Z|[+-]00:00)", copy.when)
                return f"{utc[1]} {utc[2]} UTC" if utc else copy.when[:10]

            sign, number = (text[0], text[1:]) if text[:1] in ("<", ">") else ("", text)
            try:
                number = float(number.replace(",", ""))
            except ValueError:
                number = None

            def fits(copy, *, exact):
                if written(copy) != day or (copy.text in ("<", ">")) != bool(sign):
                    return False
                want = copy.num if (unit or None) == copy.unit or not unit else canon(copy.draw.lab, copy.num, copy.unit)
                got = number if (unit or None) == copy.unit or not unit else canon(copy.draw.lab, number, unit)
                if want is None or got is None:
                    return False
                slack = 1e-9 if (unit or None) == copy.unit else 0.036 if lab == "a1c" else 0.006 + 1e-3 * abs(want)
                return abs(got - want) <= (slack if exact else 0.0051 + 1e-3 * abs(want))

            copy = next((c for c in sorted(copies, key=lambda c: (not c.true, c.draw in shown)) if fits(c, exact=True)), None)
            if copy is None:
                near = next((c for c in copies if fits(c, exact=False)), None)
                if near is not None:
                    shown.add(near.draw)
                    self.add("SILENT_WRONG", "brief-rounds-recorded-result",
                             f"{near.name}: record {near.num} {near.unit}, brief prints {value!r}",
                             "common")
                    continue
                other = next((c for c in others if fits(c, exact=True)), None)
                if other is not None:
                    self.report("brief", "other-test", None, f"{label}: prints {other.name} {day} {value}")
                    continue
                self.report("brief", "invented", None, [label, day, value])
                continue
            if not copy.true and self.failed:
                continue
            if not copy.true:
                back = copy.tag == "retracted" and self.person.has("retracted-then-old-copy")
                self.report("labs", "wrong", "retracted-then-old-copy" if back else
                            "rotating-urn" if self.person.has("rotating-urn") else copy.tag,
                            f"brief prints a replaced or withdrawn {copy.name} {day} {value}")
                continue
            if copy.draw in shown:
                self.report("labs", "duplicate", copy.tag, [label, day, value])
                continue
            shown.add(copy.draw)
            if len(day) == 10 and day != copy.draw.day.isoformat() and copy.tag != "effective-instant":
                self.add("SILENT_WRONG", "brief-prints-utc-day",
                         f"{copy.name} drawn {copy.draw.moment.isoformat()}, sent {copy.when}, brief prints {day}", "common")
        if self.failed:
            return
        told = sum(int(n) for note in re.findall(r"Results not shown: (.*?)\.(?:\s|$)", notes) for n in re.findall(r"(?:^|; )(\d+) ", note))
        named = " ".join(re.findall(r"Also on file, not shown here: (.*)", notes)).lower()
        missing = [c for c in copies if c.true and (code is None or c.code == code) and not c.draw.gone and c.draw not in shown
                   and c.num is not None and c.name.lower() not in named]
        if len({c.draw for c in missing}) <= told:
            return  # as many as the brief says it leaves out
        done = set()
        for copy in missing:
            if copy.draw in done:
                continue
            done.add(copy.draw)
            tag = copy.tag
            if tag in ("value-integer", "effective-instant"):
                continue  # already judged on op=labs
            if len(rows) >= 12 and tag not in ("other-units", "unit-spelling", "no-unit", "comparator", "value-string"):
                tag = "older"
            if code is None and copy.code != LABS[lab][0] or tag in ("uncoded", "local-code"):
                self.add("SILENT_MISSING", "name-drops-second-code",
                         f"brief {label}: {copy.name} {copy.code} {copy.when} {copy.num} {copy.unit} is not printed", "common")
                continue
            if any(c.tag in ("other-units", "unit-spelling") for c in copies) and tag is None:
                tag = "other-units"  # the majority went to the other unit, so the plain one is the one left out
            self.report("brief", "missing", tag, f"brief {label}: {copy.name} {copy.when} {copy.text or ''} {copy.num} {copy.unit} is not printed; "
                        f"{len(rows)} rows", kind="SILENT_MISSING")

    def brief_trend(self, page):
        person = self.person
        block = re.search(r"<h3>Weight</h3>(.*?)</p></div>", page, re.S)
        if self.failed and person.apple:
            return
        start = TODAY - timedelta(days=365)
        days = sorted(d for d in person.weights if d >= start)
        if not days:
            return
        text = html.unescape(re.sub(r"<[^>]+>", " ", block[1])) if block else ""
        gaps = sum((b - a).days - 1 >= 7 for a, b in zip(days, days[1:]))
        line = f"{len(days)} days with data from {days[0]} to {days[-1]}; {gaps} gap{'' if gaps == 1 else 's'} of a week"
        if line not in text:
            self.add("SILENT_WRONG", "brief-weight-coverage", [line, text[-400:]], "common")
        if self.drug_wrong:
            return
        want = self.expected(person.current_start)
        for part, pattern in (("before", r"In the (\d+) days with data .*? the average was ([\d.,]+) kg"),
                              ("after", r"After it started, the average was ([\d.,]+) kg \((\d+) days")):
            got = re.search(pattern, text, re.S)
            if (got is None) != (want[part]["mean"] is None):
                self.add("SILENT_MISSING", "brief-compare-missing", [part, text[:400]], "common")
            elif got:
                n, average = (got[1], got[2]) if part == "before" else (got[2], got[1])
                if int(n) != want[part]["n_days"] or abs(float(average.replace(",", "")) - want[part]["mean"]) > 0.0501:
                    self.add("SILENT_WRONG", "brief-compare-wrong", [part, got[0], want[part]], "common")
        slopes = re.search(r"change per week was (-?[\d.]+) kg .*? and (-?[\d.]+) kg", text, re.S)
        halves = [h["weekly_slope"] for h in want["halves"]]
        if (slopes is None) != (None in halves):
            self.add("SILENT_MISSING", "brief-slope-missing", [text[:400], halves], "common")
        elif slopes and any(abs(float(slopes[i + 1]) - halves[i]) > 0.00501 for i in (0, 1)):
            self.add("SILENT_WRONG", "brief-slope-wrong", [slopes[0], halves], "common")

    def brief_meds(self, page):
        person = self.person
        block = page.partition("<h2>Medications</h2>")[2].partition("<h2>")[0]
        rows = [[html.unescape(c) for c in re.findall(r"<td>(.*?)</td>", row, re.S)] for row in re.findall(r"<tr>(<td>.*?)</tr>", block, re.S)]
        if self.failed:
            return
        words = {"start": "start", "stop": "stop", "dose change": "dose_change"}
        got = sorted((next(words[k] for k in ("dose change", "start", "stop") if k in " ".join(r[1:])), r[-2]) for r in rows)
        want = sorted((event, day.isoformat()) for event, day in person.med_events)
        if got == want or person.med_tag in ("medication-reference",):
            return
        if person.med_tag == "medication-month-only" and got == [("start", person.start.strftime("%Y-%m"))]:
            return
        if person.med_tag == "refills":
            self.add("SILENT_WRONG", "renewed-prescription-taken-as-start", f"brief lists {got}; truth {want}", "common")
        elif person.med_tag == "start-date-corrected" and got == sorted(("start", day.isoformat()) for _, day, _ in person.user_meds):
            self.add("SILENT_WRONG", "corrected-start-date-does-not-replace-old", f"brief lists {got}; truth {want}", "plausible")
        else:
            self.add("SILENT_WRONG", "brief-medicines-wrong", [got, want], "common")


def genome(seed):
    """A light check: op=lookup returns the genotype in the file, whatever its order, strand or gaps."""
    rng = random.Random(f"genome-{seed}")
    ancestry, found, truth, rows = rng.random() < 0.5, [], {}, []
    for number in rng.sample(range(10_000_000, 99_999_999), 12):
        marker = f"rs{number}"
        pair = "".join(rng.choice("ACGT") for _ in range(2)) if rng.random() < 0.8 else rng.choice(("--", "II", "DD", "DI"))
        truth[marker] = pair
        cells = [marker, str(rng.randint(1, 22)), str(rng.randint(1, 10**8))]
        rows.append(cells + (["0", "0"] if pair == "--" else list(pair)) if ancestry else cells + [pair])
    twice = rng.choice(list(truth))
    clash = rng.random() < 0.3 and truth[twice] != "--"
    if clash:
        again = list(next(r for r in rows if r[0] == twice))
        again[3:] = (["T", "T"] if ancestry else ["TT"]) if truth[twice] != "TT" else (["A", "A"] if ancestry else ["AA"])
        rows.append(again)
    head = ("#AncestryDNA raw data download\n#build 37.1\nrsid\tchromosome\tposition\tallele1\tallele2" if ancestry
            else "# This data file generated by 23andMe\n# build 37\n# rsid\tchromosome\tposition\tgenotype")
    with Home(today=TODAY) as home:
        reply = home.capture(op="import", path=str(home.write("dna.txt", head + "\n" + "\n".join("\t".join(r) for r in rows) + "\n")))
        answer = home.call("caduceus_genome", op="lookup", rsids=[*truth, "rs5"])
        got = {r["marker"]: r for r in answer.get("results") or []}
        for marker, pair in truth.items():
            item = got.get(marker, {})
            state = "no_call" if pair == "--" else "called"
            if item.get("state") != state or (state == "called" and sorted(item.get("genotype") or "") != sorted(pair)):
                found.append(Violation(SURFACE, seed, "SILENT_WRONG", "genotype-wrong", f"{marker} {pair} {item} {reply}", [], "common"))
                break
        if got.get("rs5", {}).get("state") != "not_on_chip":
            found.append(Violation(SURFACE, seed, "SILENT_WRONG", "absent-marker-wrong", str(got.get("rs5")), [], "common"))
        if clash and "conflict" not in json.dumps(got.get(twice, {})) and got.get(twice, {}).get("state") == "called":
            told = (reply.get("counts") or {}).get("duplicates")
            found.append(Violation(SURFACE, seed, "SYNC_ONLY" if told else "SILENT_WRONG", "conflicting-duplicate-marker-first-wins",
                                   f"{twice} is {truth[twice]} and then {rows[-1][3:]}; import reply duplicates={told}; lookup "
                                   f"{got[twice].get('genotype')}", ["duplicated-marker"], "ghost"))
    return found


def check(seed):
    if seed % 20 == 19:
        return genome(seed)
    return Checker(seed).run()
