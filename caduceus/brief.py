"""The health brief: one self-contained local HTML page to read, or to show a clinician (orchestrator-owned).

It puts the user's allergies, medications, past operations, health trends (charted against medication dates), lab results and the
gene–drug evidence for their current medications on one page. Everything passes through the privacy policy;
hidden sections say only how many items were left out. No external resources; all text is escaped.
"""
from __future__ import annotations

import html
import json
import math
import os
import re
import tempfile
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from .core.policy import Category, allowed, categorize, text_visible, visible
from .core.search import medication_text

BRIEF_VERSION = "brief/1"
TREND_METRICS = (
    ("weight", "Weight"), ("lean_mass", "Lean mass"), ("protein", "Protein per day"),
    ("resting_heart_rate", "Resting heart rate"), ("steps", "Steps per day"),
    ("sleep_hours", "Sleep per night"), ("blood_glucose", "Blood glucose (device readings)"),
)
ALLERGY_WORD = re.compile(r"all?[eé]rg|intoleran|anaphyla", re.I)
LABS = (("HbA1c", "HbA1c"), ("glucose", "Glucose"), ("LDL", "LDL cholesterol"))
_EVENT = {"start": "start", "dose_change": "dose change", "stop": "stop"}
_STATUS = {"flag": "You carry the effect allele", "no_flag": "Tested: effect allele not found",
           "not_assessed": "Not assessed"}

_STYLE = """
:root{--bg:#f7f7f5;--panel:#fff;--ink:#1d1d1b;--muted:#5f5f5a;--line:#deded8;--accent:#1f5f8b;--flag:#8a4b00;
--flagbg:#fff4e5;--ok:#1e6b3a;--okbg:#e9f6ee;--na:#5f5f5a;--nabg:#f0f0ec}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--panel:#1d1d1b;--ink:#ecece8;--muted:#a3a39c;
--line:#34342f;--accent:#7cb7e0;--flag:#ffc27a;--flagbg:#3a2a12;--ok:#8fd6a8;--okbg:#14301f;--na:#b5b5ae;
--nabg:#2a2a26}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:24px 16px 48px}h1{font-size:28px;margin:0 0 4px}
h2{font-size:20px;margin:32px 0 8px}h3{font-size:16px;margin:16px 0 6px}
.lede,.note,footer{color:var(--muted)}.note{font-size:14px}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:10px 0}
.chart{background:#fff;border-radius:8px;padding:6px;overflow-x:auto}.chart svg{width:100%;height:auto;min-width:480px}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--line);vertical-align:top}.meds td:nth-last-child(2){white-space:nowrap}th{color:var(--muted);font-weight:600}
.badge{display:inline-block;border-radius:999px;padding:1px 9px;font-size:13px;font-weight:600}
.flag{color:var(--flag);background:var(--flagbg)}.no_flag{color:var(--ok);background:var(--okbg)}
.not_assessed{color:var(--na);background:var(--nabg)}.warn{border-left:4px solid var(--accent)}
"""


def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _num(value, digits=1) -> str:
    if value is None:
        return "–"
    try:
        return f"{float(value):,.{digits}f}"
    except (TypeError, ValueError):
        return _e(value)


_SOURCE = {"fhir": "Health records", "apple_health": "Apple Health", "user": "You"}
_UNIT = {"count/min": "bpm", "count": "steps"}


def _value(value) -> str:
    """A result as it was recorded: 0.004, 8.1 or 168, never 0, 8.10 or 168.00."""
    if value is None:
        return "–"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return _e(value)
    if not math.isfinite(number):
        return "–"
    text = f"{Decimal(f'{number:.15g}'):,f}"  # 7.999999999999999 is a computer's 8
    return text.rstrip("0").rstrip(".") if "." in text else text


def _medications(vault) -> list[dict]:
    return [dict(r) for r in vault.execute(
        "SELECT id, drug, brand, event, dose, occurred_on, source, note, category FROM medication_event "
        "ORDER BY occurred_on, id")]


def _is_day(value) -> bool:
    """A full date: records may give only a month or a year, and no day is ever invented."""
    try:
        date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return False
    return len(str(value)) >= 10


def _not_current(m) -> bool:
    """A record that said the medication is not current (stopped or completed with no stop date)."""
    try:
        note = json.loads(m.get("note") or "{}")
    except ValueError:  # a note the user typed
        return False
    return isinstance(note, dict) and note.get("current") is False and m["event"] == "start"


def _current(meds) -> list[str]:
    last = {}
    # Every event in order: a row of the table can hold a prescription written after the next row's day.
    for m in sorted((e for m in meds for e in (m, *m["renewed"])), key=lambda e: (e["occurred_on"] or "", e["id"])):
        last[m["drug"]] = {**m, "note": m["own_note"]}
    return [drug for drug, m in last.items() if m["event"] != "stop" and not _not_current(m)]


# The slash of "Metformin 500 mg/sitagliptin 50 mg": a strength before it, and a name with its own strength after it. A unit
# or a pack size ("44 mcg/actuat inhaler 120", "100 unit/milliliter 10 ml") is no second medicine.
_STRENGTH = r"(?<![\d.,])\d[\d.,]*\s*(?:mg|mcg|ug|g|iu|units?|meq|mmol|%)"
_PACKED = (r"(?:(?:drop(?:per)?|pen|tube|pump|packet|sachet|bottle|blister|cartridge|syringe|lozenge|cap(?:sule|let)?|hour|gram|unit|dose|vial|week(?:ly)?|scoop|injection|pack|aerosol|cream|ointment|gel|lotion|foam|powder|solution|suspension|liquid)s?\b"
           r"|actuat|spray|puff|inhal|tablet|patch|millilit|ampo?ul|auto-?inject|applicat|supposit)")
_COMBINED = re.compile(rf"({_STRENGTH})\s*/\s*(?=(?!{_PACKED})"
                       rf"[a-z][a-z-]{{3,}}(?: [a-z-]+){{0,3}} {_STRENGTH}(?![a-z]))", re.I)


def _markers(vault, meds):
    """One mark in a chart for each course of a medicine: another strength is no new start, a combination is."""
    from .ops import canonical_drug, course_starts, short_drug

    medicines = {}
    for event in (e for m in meds for e in (m, *m["renewed"])):
        parts = _COMBINED.sub(r"\1 / ", event["drug"]).split(" / ")
        key = " / ".join(canonical_drug(part) or _medicine(part) for part in map(str.casefold, parts))
        medicines.setdefault(key, (parts, []))[1].append(event)
    marks = [{"day": course["date"][:10], "label": f"{' / '.join(map(short_drug, parts))} {_EVENT['start']}"}
             for parts, events in medicines.values() for course in course_starts(vault, events) if _is_day(course["date"])]
    return sorted(marks, key=lambda mark: mark["day"])


def _try(fn, *args, **kwargs):
    from .tools import ToolError

    try:
        return fn(*args, **kwargs), None
    except ToolError as exc:
        return None, str(exc)


def _meds_section(meds, hidden) -> tuple[str, int]:
    """*meds* are the medications the policy shows; *hidden* counts the rest."""
    if not meds:
        if hidden:
            return "", hidden
        return ("<h2>Medications</h2><p class='note'>No medications recorded. Ask your agent to record one "
                "(it will show you the details to confirm).</p>"), 0
    from .ops import display_drug

    brand, dose = any(m["brand"] for m in meds), any(m["dose"] for m in meds)  # no empty columns

    def row(m):
        event, again = _EVENT.get(m["event"], m["event"]), m["renewed"]
        if again:
            event += f"; prescribed again {len(again)} time{'s'[:len(again) - 1]}, last on {again[-1]['occurred_on']}"
        event += " (no longer taken; stop date unknown)" if _not_current(m) else ""
        cells = [display_drug(m["drug"])] + ([m["brand"] or ""] if brand else []) + [event]
        cells += ([m["dose"] or ""] if dose else []) + [(m["occurred_on"] or "")[:10] or "date unknown",
                                                        _SOURCE.get(m["source"], m["source"])]
        return "<tr>" + "".join(f"<td>{_e(c)}</td>" for c in cells) + "</tr>"

    heads = ["Drug"] + (["Brand"] if brand else []) + ["Event"] + (["Dose"] if dose else []) + ["Date", "Source"]
    return ("<h2>Medications</h2><div class='panel'><table class='meds'><tr>" + "".join(f"<th>{h}</th>" for h in heads) +
            "</tr>" + "".join(row(m) for m in meds) + "</table></div>"), hidden


def _history(vault, policy, kind) -> tuple[list[dict], int]:
    """The visible entries with their source, last recorded first, and how many the policy hides."""
    from .health import history

    rows = vault.execute("SELECT * FROM health_history WHERE kind=? ORDER BY recorded DESC, id DESC", (kind,)).fetchall()
    shown = [{**history.entry_of(row), "source": row["source"], "when": history.when_text(history.entry_of(row)),
              "status": history.status_text(history.entry_of(row))} for row in rows if history.shown(policy, row)]
    return shown, len(rows) - len(shown)


def _history_table(entries, columns) -> str:
    """Entries that read the same (one allergy listed by two providers) take one row, with the last recorded date."""
    rows, seen = [], set()
    for entry in entries:
        cells = [get(entry) or "" for _head, get in columns]
        mark = (entry["name"].casefold(), entry["details"].get("note"), entry["when"], *cells[1:], entry["source"])
        if mark in seen:
            continue
        seen.add(mark)
        when = entry["when"] or "not known" + (f"; recorded {entry['recorded']}" if entry["recorded"] else "")
        note = entry["details"].get("note")
        first = _e(cells[0]) + (f"<div class='note'>{_e(note)}</div>" if note else "")
        rows.append([first, *map(_e, cells[1:]), _e(when), _e(_SOURCE.get(entry["source"], entry["source"]))])
    heads = [head for head, _get in columns] + ["Onset" if entries[0]["kind"] == "allergy" else "Date", "Source"]
    keep = [i for i in range(len(heads)) if any(row[i] for row in rows)]  # no empty columns
    return ("<div class='panel'><table><tr>" + "".join(f"<th>{heads[i]}</th>" for i in keep) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{row[i]}</td>" for i in keep) + "</tr>" for row in rows) + "</table></div>")


def _none_known(entries) -> str:
    """Statements such as "No known allergies", word for word with their date, never as an entry."""
    lines = {}
    for entry in entries:
        said = "You said" if entry["source"] == "user" else "Your health records say"
        when = entry["when"] or (f"recorded {entry['recorded']}" if entry["recorded"] else "no date given")
        when = "; ".join(filter(None, (when, entry["status"] if entry["status"] != "completed" else None)))
        note = entry["details"].get("note")
        lines.setdefault((said, entry["name"].casefold(), entry["status"], note),
                         f"<p>{said} “{_e(entry['name'])}” ({_e(when)}).</p>"
                         + (f"<p class='note'>Note with it: {_e(note)}</p>" if note else ""))
    return "".join(lines.values())


def _allergy_matches(entries, meds) -> str:
    """Each allergy that shares its name with a current medication, as two recorded facts side by side."""
    from .ops import display_drug, same_drug

    current, lines = set(_current(meds)), {}
    for entry in entries:
        kinds = entry["details"].get("allergens")
        if kinds and not {"medication", "biologic"} & set(kinds):
            continue
        name = " ".join(re.sub(r"\b(?:allerg\w*|intoleran\w*|adverse reaction|drug|substance|finding|to)\b|[():]", " ",
                               entry["name"].lower()).split())
        if len(name) < 3:
            continue
        phrase = re.compile(rf"(?<![a-z0-9]){re.escape(name.removesuffix('s'))}s?(?![a-z0-9])")
        for m in meds:
            if m["drug"] in current and any(same_drug(name, n) or phrase.search(n.lower())
                                            for n in (m["drug"], m["brand"]) if n):
                extra = "; ".join(x for x in (entry["details"].get("reaction"), entry["status"]) if x)
                lines[(entry["name"], m["drug"])] = (
                    f"<tr><td>{_e(entry['name'])}{' (' + _e(extra) + ')' if extra else ''}</td>"
                    f"<td>{_e(display_drug(m['drug']))}{' (' + _e(m['brand']) + ')' if m['brand'] else ''}</td></tr>")
    if not lines:
        return ""
    return ("<div class='panel warn'><h3>On both lists</h3><table><tr><th>Recorded allergy or intolerance</th>"
            f"<th>Recorded current medication</th></tr>{''.join(lines.values())}</table><p class='note'>Matched by name "
            "only; related medicines are not compared.</p></div>")


def _history_section(vault, policy, kind, heading, noun, columns, order, extra=lambda entries: "") -> tuple[str, int]:
    from .health import replay

    shown, hidden = _history(vault, policy, kind)
    notes = [replay.UNREAD] if replay.pending(vault) else []
    if hidden:
        notes.append(f"{hidden} {'entry here is' if hidden == 1 else 'entries here are'} hidden by your privacy settings.")
    elif not shown:
        notes.append(f"No {noun} are recorded in Caduceus. That doesn't mean there are none.")
    from .health import fhir

    notes += filter(None, [fhir.left_out(vault, policy, {"allergy": "AllergyIntolerance", "procedure": "Procedure"}[kind])])
    entries = sorted((e for e in shown if not e["details"].get("none_known")), key=order)
    return (f"<h2>{heading}</h2>" + "".join(f"<p class='note'>{note}</p>" for note in notes)
            + _none_known(e for e in shown if e["details"].get("none_known"))
            + (_history_table(entries, columns) if entries else "") + extra(entries)), hidden


def _journal_allergies(vault, policy) -> str:
    """The dates of notes that mention an allergy: before 0.11.0 the journal was the only place for one."""
    if not allowed(policy, Category.RECORDS):
        return ""
    days = sorted({row["ts"][:10] for row in vault.execute("SELECT ts,text,category FROM journal")
                   if ALLERGY_WORD.search(row["text"]) and visible(policy, row["category"], kind="journal")
                   and text_visible(policy, row["text"])})
    if not days:
        return ""
    more = f" and {len(days) - 3} earlier" if len(days) > 3 else ""
    return (f"<p class='note'>Your journal mentions an allergy or intolerance on {_e(', '.join(days[-3:]))}{more}. It may be about "
            "someone or something else. Notes are not read into this list: please check that nothing is missing.</p>")


def _allergies_section(vault, policy, meds) -> tuple[str, int]:
    detail = lambda key: lambda e: e["details"].get(key)
    columns = (("Substance", lambda e: e["name"]), ("Type", lambda e: ", ".join(
        [*filter(None, [e["details"].get("type")]), *e["details"].get("allergens", ())])),
        ("Reaction", detail("reaction")), ("Criticality", detail("criticality")), ("Status", lambda e: e["status"]))
    return _history_section(vault, policy, "allergy", "Allergies and intolerances", "allergies or intolerances", columns,
                            lambda e: (e["details"].get("criticality") != "high", e["name"].casefold()),
                            lambda entries: _journal_allergies(vault, policy) + _allergy_matches(entries, meds))


def _procedures_section(vault, policy) -> tuple[str, int]:
    columns = (("Operation or procedure", lambda e: e["name"]), ("Body site", lambda e: e["details"].get("body_site")),
               ("Status", lambda e: e["status"]))
    newest_first = lambda e: tuple(-int(part) for part in (e["occurred"] or e["details"].get("until") or "0").split("-"))
    return _history_section(vault, policy, "procedure", "Operations and procedures", "operations or procedures", columns,
                            newest_first)


def _compare_text(cmp: dict, unit: str, drug: str) -> str:
    before, after = cmp.get("before") or {}, cmp.get("after") or {}
    halves = after.get("halves") or [{}, {}]
    parts = []
    if before.get("mean") is not None:
        parts.append(f"In the {_e(before.get('n_days'))} days with data in the 4 weeks before {_e(drug)} started "
                     f"({_e(cmp.get('pivot'))}), the average was {_num(before['mean'])} {_e(unit)}.")
    if after.get("mean") is not None:
        parts.append(f"After it started, the average was {_num(after['mean'])} {_e(unit)} "
                     f"({_e(after.get('n_days'))} days with data).")
    first, second = halves[0].get("weekly_slope"), halves[1].get("weekly_slope") if len(halves) > 1 else None
    if first is not None and second is not None:
        parts.append(f"The change per week was {_num(first, 2)} {_e(unit)} in the first half of that period and "
                     f"{_num(second, 2)} {_e(unit)} in the second half.")
    if not parts:
        return ""
    return ("<p>" + " ".join(parts) + "</p><p class='note'>Descriptive only: a change over time does not show that "
            "the medication caused it.</p>")


def _pivot_start(starts):
    """Prefer the latest GLP-1 start for weight and lean mass, matching the chat; otherwise use the latest start."""
    if not starts:
        return None
    from .ops import canonical_drug, glp1_drugs

    glp1 = glp1_drugs()
    chosen = [m for m in starts if canonical_drug(m["drug"]) in glp1 or canonical_drug(m.get("brand") or "") in glp1]
    return (chosen or starts)[-1]


def _medicine(name) -> str:
    """A medication's name without its strength: "24 HR metformin 500 mg tablet" -> "metformin"."""
    name = re.sub(r"^\d+ hr ", "", " ".join(name.casefold().split()))
    return re.split(r"\s+\d[\d.,]*\s*(?:mg|mcg|ug|g|ml|iu|units?|meq|mmol|%)", name)[0]


def _course_day(vault, meds, latest) -> str | None:
    """The day the chat compares around for this medicine: the first of its course, whatever the strength."""
    from .ops import canonical_drug, course_starts, same_drug

    name = _medicine(latest["drug"])
    asked = canonical_drug(latest["drug"]) or name

    def alike(other):  # "levothyroxine" and "levothyroxine sodium", never "insulin glargine" and "insulin lispro"
        return f"{name} ".startswith(f"{other} ") or f"{other} ".startswith(f"{name} ")

    events = [e for m in meds for e in (m, *m["renewed"])
              if alike(_medicine(e["drug"])) or any(same_drug(asked, n) for n in (e["drug"], e["brand"]) if n)]
    days = [course["date"] for course in course_starts(vault, events) if _is_day(course["date"])]
    return days[-1][:10] if days else None


def _trend_section(vault, samples, meds, policy, today) -> tuple[str, int]:
    trends_mod = _module("health.trends")
    if trends_mod is None:
        return "", 0
    if not allowed(policy, Category.WELLNESS):
        return "", 1
    blocks, start = [], today - timedelta(days=365)
    starts = [m for m in meds if m["event"] == "start" and _is_day(m["occurred_on"])]
    latest = _pivot_start(starts)
    begun = latest and _course_day(vault, meds, latest)
    markers = _markers(vault, meds)
    daily = {metric: trends_mod._points(samples, metric, start, today) for metric, _label in TREND_METRICS}
    for metric, label in TREND_METRICS:
        series, _err = _try(_lane(trends_mod.trend), samples, metric, start=start, end=today, bucket="week")
        if not series or not series.get("points"):
            continue
        unit = series.get("unit") or ""
        svg = trends_mod.trend_svg(series["points"], unit=_UNIT.get(unit, unit), title=f"{label}, weekly average",
                                   markers=markers)
        cov = series.get("coverage") or {}
        text = ""
        if begun and metric in ("weight", "lean_mass"):
            from .ops import canonical_drug, default_after_days, display_drug, short_drug

            pivot = date.fromisoformat(begun)
            # The same window as caduceus_trend op=compare, so the brief and the chat give the same numbers.
            cmp, _err = _try(_lane(trends_mod.compare_windows), samples, metric, pivot=pivot, before_days=28,
                             after_days=default_after_days(samples, metric, pivot, today))
            if cmp:
                known = canonical_drug(latest["drug"])
                text = _compare_text(cmp, unit, short_drug(latest["drug"]) if known else display_drug(_medicine(latest["drug"])))
        first_day, last_day = str(cov.get("first_day") or ""), str(cov.get("last_day") or "")
        gaps = sum(1 for g in cov.get("gaps") or []  # only gaps inside the data, not the months before it began
                   if first_day <= str(g.get("start", "")) and str(g.get("end", "")) <= last_day)
        blocks.append(
            f"<div class='panel'><h3>{_e(label)}</h3><div class='chart'>{svg}</div>{text}"
            f"<p class='note'>{_e(cov.get('days_with_data'))} days with data from {_e(cov.get('first_day'))} to "
            f"{_e(cov.get('last_day'))}; {gaps} gap{'s' if gaps != 1 else ''} of a week or more. Source: "
            f"{_e(', '.join(sorted({s for p in series['points'] for s in p['sources']})))} "
            f"({_e(series.get('source_policy'))}); calculation {_e(series.get('calc_version'))}.</p></div>")
    from .ops import answer_notes

    notes = answer_notes(vault, samples, daily, start, today, today)
    if notes:
        blocks.append("".join(f"<p class='note'>{_e(note)}</p>" for note in notes))
    if not blocks:
        return "", 0
    return "<h2>Health trends</h2>" + "".join(blocks), 0


def _labs_section(vault, policy, lab_codes=None) -> tuple[str, int]:
    from .ops import _LOINC, _lab_matches, lab_series

    fhir = _module("health.fhir")
    if fhir is None:
        return "", 0
    if not allowed(policy, Category.RECORDS):
        return "", 1
    trends_mod = _module("health.trends")
    blocks, withheld, uncoded = [], 0, {}
    labs = LABS
    if lab_codes:  # a hospital's own code, or none, can't be matched to a specialty: such tests are named, not left out unsaid
        for row in vault.execute("SELECT * FROM observation WHERE value_num IS NOT NULL OR value_text IS NOT NULL "
                                 "ORDER BY name COLLATE NOCASE,id"):
            if _LOINC.match(row["code"] or ""):
                continue
            name = " ".join((row["name"] or "").split())
            if name and name.casefold() not in uncoded and fhir.observation_visible(policy, row):
                kinds = {*fhir.observation_categories(json.loads(row["raw_json"] or "{}"))}
                if "laboratory" in kinds or kinds <= {"unspecified", "other"}:  # not a pulse or a questionnaire
                    uncoded[name.casefold()] = name if len(name) <= 80 else name[:79] + "…"
    if lab_codes is not None:
        # Read only the requested codes, without the discovery list's 300-series cap. U3b's query and
        # series helpers retain code-system boundaries, conversions, privacy and recorded ranges.
        selected = {}
        for row in vault.execute(
                "SELECT code_system,code,name,value_text,raw_json,category,interpretation,unit FROM observation "
                f"WHERE code IN ({','.join('?' * len(lab_codes))}) ORDER BY effective_at,id", lab_codes):
            query = fhir.observation_query(row["code_system"], row["code"], row["name"])
            selected.setdefault(query, row["code"])
            if fhir.observation_visible(policy, row):
                selected[query] = row["name"]
        labs = sorted(selected.items(), key=lambda item: item[1])
    labs, counted = list(labs), set()
    while labs:
        lab, label = labs.pop(0)
        series, _err = _try(lab_series, vault, lab, policy)
        if not series:
            continue
        withheld += series.get("withheld", 0) if lab not in counted else 0
        if series.get("matches"):  # several tests share the word: each gets its own panel under its own name
            labs[:0] = [(test["query"], test["name"]) for test in series["matches"]]
            counted.update(test["query"] for test in series["matches"])  # their hidden rows are in this reply's count
            continue
        if series.get("asked"):
            label = series["name"]
        points = [p for p in series.get("points") or [] if p.get("value") is not None or p.get("value_text")]
        points += [p for p in series.get("unplotted_points") or []  # "<9.1", "Negative"
                   if p.get("unit_note") or (p.get("value_text") and p.get("unit") in (None, "", series.get("unit")) and p not in points)]
        points.sort(key=lambda p: fhir._instant(p["date"]))
        for p in (p for p in points if p.get("converted_from")):  # only these are rounded, never a recorded number
            p["value"], *limits = (n if n is None else round(n, 2) for n in (p["value"], *p["reference_range"].values()))
            p["reference_range"] = dict(zip(p["reference_range"], limits))
        if lab_codes is not None:  # the same name under another code, or with none
            same = "HbA1c" if lab in fhir.ALIASES["hba1c"] else label
            series["other_tests"] = [t for t in _lab_matches(vault, same, policy)[0] if t["query"] not in selected
                                     and (t["rank"] == 0 or same == "HbA1c")]
        for test in series.get("other_tests") or []:
            uncoded.pop(" ".join(test["name"].split()).casefold(), None)  # named beside its own test
        others = "; ".join(test["name"] + (f" ({test['query']})" if test["name"] == label else "")
                           for test in series.get("other_tests") or [])
        others = f"<p class='note'>Also on file, not shown here: {_e(others)}</p>" if others else ""
        if series.get("specimen_note"):
            others = f"<p class='note'>{_e(series['specimen_note'])}</p>" + others
        blank = [p for p in series.get("unplotted_points") or [] if p.get("value") is None and not p.get("value_text")]
        units = Counter(series.get("other_units") or {})
        units.subtract(p.get("unit") or "unknown" for p in (*points, *blank) if p.get("unit") != series.get("unit"))
        left = {"older": len(points) - 12, **{f"in {u}" if u != "unknown" else "with no unit": n for u, n in units.items()},
                "with no readable value": len(blank), "from another specimen": series.get("other_specimen", {}).get("count", 0)}
        converted = Counter(f"from {p['converted_from']}" for p in points[-12:] if p.get("converted_from"))
        for lead, parts in (("converted", converted), ("not shown", left)):
            text = "; ".join(f"{n} {what}" for what, n in parts.items() if n > 0)
            others = (f"<p class='note'>Results {lead}: {_e(text)}.</p>" if text else "") + others
        if not points:
            if others:
                blocks.append(f"<div class='panel'><h3>{_e(label)}</h3>{others}</div>")
            continue
        unit = series.get("unit") if isinstance(series.get("unit"), str) else ""
        chart = ""
        plotted = [p for p in points if not p.get("unit_note")]
        numbers = [abs(p["value"]) for p in plotted if p.get("value") is not None]
        if trends_mod is not None and unit and len(numbers) > 1 and max(numbers) >= 0.1:  # its axis has two decimals
            chart = f"<div class='chart'>{trends_mod.trend_svg(plotted, unit=unit, title=f'{label} over time')}</div>"
            left_out = ((len(plotted) - len(numbers), "recorded with a sign or in words"), (len(points) - len(plotted), "recorded without a unit"))
            if words := "; ".join(f"{n} {how}" for n, how in left_out if n):
                chart += f"<p class='note'>Not in the chart: {words}.</p>"
        rows = "".join(
            f"<tr><td>{_e(_result_day(p['date'], fhir))}</td><td>"
            f"{_value(p['value']) if p.get('value') is not None else _e(p.get('value_text'))} {_e(p.get('unit') or ('(no unit)' if p.get('unit_note') else ''))}</td>"
            f"<td>{_e(_point_range(p))}</td><td>{_e(p.get('interpretation') or '')}</td></tr>"
            for p in points[-12:])
        blocks.append(f"<div class='panel'><h3>{_e(label)}</h3>{chart}<table><tr><th>Date</th><th>Result</th>"
                      f"<th>Reference range</th><th>Flag</th></tr>{rows}</table>{others}</div>")
    if uncoded:
        names = [*uncoded.values()][:40] + ([f"and {len(uncoded) - 40} more"] if len(uncoded) > 40 else [])
        blocks.append("<p class='note'>On file without a standard code, so this brief can't tell whether they belong here: "
                      f"{_e('; '.join(names))}. Your agent can show each one by name.</p>")
    if not blocks:
        return "", withheld
    return "<h2>Lab results from your records</h2>" + "".join(blocks), withheld


def _result_day(when, fhir) -> str:
    """The recorded day. A time given in UTC may fall on another day for the patient, so it is printed as it is."""
    utc = fhir.UTC_TIME.fullmatch(when)
    return f"{utc[1]} {utc[2]} UTC" if utc else when[:10]


def _point_range(point) -> str:
    if point.get("reference_range_mismatch"):
        bare = point.get("value") is not None and not point.get("unit")
        return "not comparable: the result has no unit" if bare else "not comparable: different units"
    if point.get("reference_range_by_group"):
        return "given per group, such as sex or age"
    return _range(point.get("reference_range"))


def _range(ref) -> str:
    if not isinstance(ref, dict) or (ref.get("low") is None and ref.get("high") is None):
        return ""
    if ref.get("low") is None:
        return f"below {_value(ref['high'])}"
    if ref.get("high") is None:
        return f"above {_value(ref['low'])}"
    return f"{_value(ref['low'])} to {_value(ref['high'])}"


def _genes_section(vault, meds, policy, genes=None) -> tuple[str, int]:
    from .ops import _pack_calls, _pgx, display_drug

    if _module("knowledge.pack") is None or _module("genome.calls") is None:
        return "", 0
    if not allowed(policy, Category.PGX):
        return "", 1
    drugs = _current(meds)
    if not drugs:
        return "", 0
    loaded, err = _try(_pack_calls, vault)
    if loaded is None:
        return f"<h2>Genes and your medications</h2><p class='note'>{_e(err)}</p>", 0
    pack, calls = loaded
    blocks, withheld = [], 0
    for drug in drugs:
        result = _pgx(pack, drug, calls, policy, vault=vault)
        withheld += result.get("withheld", 0)
        entries = result.get("entries") or []
        if genes is not None:
            entries = [e for e in entries if e.get("gene") in genes]
            if not entries:
                continue
        if not entries:
            blocks.append(f"<div class='panel'><h3>{_e(display_drug(drug))}</h3><p class='note'>"
                          f"{_e(result.get('note') or 'No gene–drug evidence in the knowledge pack.')}</p></div>")
            continue
        rows = []
        for entry in entries:
            status = entry.get("status", "not_assessed")
            mine = ", ".join(f"{k} {v}" for k, v in (entry.get("your_genotypes") or {}).items()) or "–"
            src = (entry.get("sources") or [{}])[0] if entry.get("sources") else {}
            cite = ", ".join(str(x) for x in (src.get("journal"), src.get("year")) if x)
            if src.get("pmid"):
                cite += f" · PMID {src['pmid']}"
            rows.append(
                f"<tr><td>{_e(entry.get('gene'))}</td><td>{_e(mine)}</td><td><span class='badge {_e(status)}'>"
                f"{_e(_STATUS.get(status, status))}</span></td><td>{_e(entry.get('finding'))}"
                f"<div class='note'>Evidence: {_e(entry.get('evidence') or entry.get('evidence_level') or '')}"
                f"{' · ' + _e(cite) if cite else ''}</div></td></tr>")
        blocks.append(f"<div class='panel'><h3>{_e(display_drug(drug))}</h3><table><tr><th>Gene</th><th>Your genotype</th>"
                      f"<th>Status</th><th>What it means</th></tr>{''.join(rows)}</table></div>")
    disclaimer = ""
    try:
        from .knowledge.pack import PRINTED_NOTE as disclaimer
    except ImportError:
        pass
    return ("<h2>Genes and your medications</h2>" + "".join(blocks)
            + (f"<p class='note'>{_e(disclaimer)}</p>" if disclaimer else "")), withheld


def _module(name):
    import importlib

    try:
        return importlib.import_module(f"{__package__}.{name}")
    except ImportError:
        return None


def _lane(fn):
    from .ops import _lane as wrap

    return lambda *a, **k: wrap(fn, *a, **k)


def write_brief(vault, samples, out_dir, *, policy, today=None, specialty="general", questions=None) -> Path:
    from .ops import courses, medication_visible
    from .tools import ToolError

    specialties = json.loads((Path(__file__).parent / "knowledge" / "data" / "specialties.json").read_text(encoding="utf-8"))
    if not isinstance(specialty, str) or specialty not in specialties:
        raise ToolError("unknown specialty; use one of: " + ", ".join(specialties))
    selected = specialties[specialty]
    questions = [] if questions is None else questions
    if (not isinstance(questions, list) or len(questions) > 10
            or any(not isinstance(q, str) or len(q) > 500 for q in questions)):
        raise ToolError("questions must be a list of at most 10 strings, each at most 500 characters")
    today = today or date.today()
    recorded = _medications(vault)
    # Each medication passes the policy on its own category (a contraceptive is reproductive), once, here: every
    # section below sees only the medications the policy shows.
    meds = [m for m in recorded if medication_visible(policy, m["category"], text=medication_text(vault, m))]
    hidden_meds, meds = len(recorded) - len(meds), courses(vault, meds)
    sections, withheld = [], 0
    for build in (lambda: _allergies_section(vault, policy, meds), lambda: _meds_section(meds, hidden_meds),
                  lambda: _procedures_section(vault, policy), lambda: _trend_section(vault, samples, meds, policy, today),
                  lambda: _labs_section(vault, policy, selected["labs"]),
                  lambda: _genes_section(vault, meds, policy, selected["genes"])):
        body, hidden = build()
        withheld += hidden
        if body:
            sections.append(body)
    history = vault.execute("SELECT count(*) FROM health_history").fetchone()[0]
    if not recorded and not history and len(sections) <= 3:  # only the "none recorded" placeholders
        sections = ["<p>Nothing to show yet. Import an Apple Health export, your records or your DNA raw "
                    "data first, or ask your agent to record a medication, an allergy or an operation.</p>",
                    *(s for s in sections if "<h2>Medications" not in s)]
    shown_questions = [q for q in questions if text_visible(policy, q)
                       and (allowed(policy, Category.GENERAL) or categorize(text=q) != Category.GENERAL)]
    withheld += len(questions) - len(shown_questions)
    if shown_questions:
        sections.append("<h2>Your questions</h2><ol>" + "".join(f"<li>{_e(q)}</li>" for q in shown_questions) + "</ol>")
    prepared_for = f"<p>Prepared for: {_e(selected['title'])}</p>" if specialty != "general" else ""
    hidden_note = (f"<p class='panel warn'>{withheld} item{'s' if withheld != 1 else ''} hidden by your privacy "
                   "settings.</p>" if withheld else "")
    page = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>Health brief</title>"
        f"<style>{_STYLE}</style></head><body><main><h1>Your health brief</h1>"
        f"<p class='lede'>Prepared on this machine on {_e(today.isoformat())} from your own records. Information "
        "with limits, not medical advice: talk to your prescriber before changing any medication.</p>"
        f"{prepared_for}{hidden_note}{''.join(sections)}"
        f"<footer><p>Caduceus {BRIEF_VERSION}. This page was made on this machine and is stored only here.</p></footer>"
        "</main></body></html>")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"-{specialty}" if specialty != "general" else ""
    path = out_dir / f"health-brief-{today.isoformat()}{suffix}.html"
    fd, part = tempfile.mkstemp(dir=out_dir, prefix=path.name + ".", suffix=".part")  # never shared by two writers
    os.close(fd)
    try:
        Path(part).write_text(page, encoding="utf-8")
        os.replace(part, path)
    finally:
        if os.path.exists(part):
            os.unlink(part)
    return path
