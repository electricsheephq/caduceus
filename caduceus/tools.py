"""The four Caduceus tools and ``/caduceus``. Handlers return JSON strings and never raise.

Every result passes through the privacy policy. Long imports run in the background (core.jobs).
"""
from __future__ import annotations

import json
import logging

LOG = logging.getLogger("caduceus")

NEVER_READ = (
    "Never open or read the user's DNA, health or records files yourself: pass the file's absolute path to "
    "caduceus_capture op=import (op=lab_report for a laboratory report as PDF or photo) and query the vault with these tools. "
    "The only exception is a picture that op=lab_report asks you to look at."
)
MEDICATION_RULE = ("Never suggest starting, stopping or changing a medication or its dose; for any medication "
                   "decision, say to talk to the prescriber.")


def _obj(properties: dict, required=()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


STR = {"type": "string"}
STRS = {"type": "array", "items": {"type": "string"}}

TOOLS = (
    {
        "name": "caduceus_search",
        "description": (
            "Search the user's private Caduceus health vault on this machine: DNA annotations, research items, lab "
            "results, conditions, medications, allergies and intolerances, past operations and procedures, journal and "
            "phenotype notes. Returns cited snippets; fetch one record in full "
            'with ref. List recorded kinds with kinds=["medication"] and no query. '
            'For "what am I allergic to?" or past operations, list kinds=["allergy"], then ["procedure"], '
            "each with limit=25; an empty list means none are recorded, not that there are none. not_listed counts the "
            "matches the limit left out. " + NEVER_READ
        ),
        "parameters": _obj({
            "query": {"type": "string", "description": "Words to find, e.g. 'simvastatin' or 'GLP1R weight'; omit to list kinds."},
            "kinds": {"type": "array", "items": {"type": "string", "enum": [
                "annotation", "assertion", "research", "observation", "condition", "medication", "journal",
                "finding", "pgx", "report", "phenotype", "allergy", "procedure"]}, "description": "Only these record kinds; omit query to list them newest first."},
            "ref": {"type": "string", "description": "Fetch one record in full by the ref a search returned."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 25},
        }),
    },
    {
        "name": "caduceus_genome",
        "description": (
            "The user's own genotypes and what they mean, from their imported DNA raw data and variant report. "
            "op=lookup (rsids), gene (a gene symbol), pgx (a drug name: gene-drug evidence from CPIC and published "
            "research, with each marker called, absent or not on the chip), derived (APOE, CYP2C19 and other "
            "combined calls), summary (what is imported, top findings), filter (findings by magnitude, repute or "
            "topic), report (rebuild the variant report as a local HTML file). Consumer chips miss rare variants "
            "and can be wrong; results say so. For medication questions, op=pgx gives the user's own gene–drug evidence. "
            + MEDICATION_RULE + " " + NEVER_READ
        ),
        "parameters": _obj({
            "op": {"type": "string", "enum": ["lookup", "gene", "pgx", "derived", "summary", "filter", "report"]},
            "rsids": STRS,
            "gene": STR,
            "drug": {"type": "string", "description": "Generic or brand name, e.g. 'semaglutide' or 'Ozempic'."},
            "topic": STR,
            "min_magnitude": {"type": "number"},
            # No enum: Hermes checks deferred calls against this schema, which would refuse "BAD" or " bad "
            # before the handler normalises them.
            "repute": {"type": "string", "description": "good, bad or neutral. Case does not matter; results use lowercase."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        }, required=["op"]),
    },
    {
        "name": "caduceus_trend",
        "description": (
            "Deterministic numbers from the user's health sources and lab results. op=metrics (what exists), "
            "series (values bucketed by day, week or month), compare (before vs after a date or a medication's "
            "start), labs (a lab result over time, e.g. HbA1c), check (today's out-of-range signals). Trend series "
            "include units, source, coverage gaps and the calculation version. Quote numbers exactly. "
            "Oura: op=scores shows daily scores, bedtime guidance, rest mode and tags. op=tags lists tags or "
            "compares a metric on tagged and untagged days. op=oura reads collection fields. See op=metrics for every metric. "
            "Computed signals: op=sleep_timing, op=recovery, op=strain, op=breathing_review and opt-in op=checkin. "
            "For a question about how a medication is working, also call caduceus_genome op=pgx for that drug. "
            "Leave out after_days to cover the data after the start, up to a year; before_days defaults to 28 days. "
            + MEDICATION_RULE
        ),
        "parameters": _obj({
            "op": {"type": "string", "enum": ["metrics", "series", "compare", "labs", "check", "scores", "tags", "oura",
                                               "sleep_timing", "recovery", "strain", "breathing_review", "checkin"]},
            "metric": {"type": "string", "description": "e.g. weight, lean_mass, protein, waist, steps, resting_heart_rate, sleep_hours."},
            "lab": {"type": "string", "description": "Lab name or LOINC code, e.g. 'HbA1c' or '4548-4'. "
                                                    "If the reply lists `matches`, ask again with one's `query`."},
            "start": {"type": "string", "description": "ISO date."},
            "end": {"type": "string", "description": "ISO date."},
            "from": {"type": "string", "description": "First ISO date for Oura scores, tags or records, inclusive."},
            "to": {"type": "string", "description": "Last ISO date for Oura scores, tags or records, inclusive."},
            "collection": {"type": "string", "description": "Oura collection for op=oura. Omit to list collections."},
            "tag": {"type": "string", "description": "Filter op=tags by type code or custom name."},
            "show_comments": {"type": "boolean", "description": "Include visible Oura tag comments and legacy text."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Records per page for op=oura."},
            "offset": {"type": "integer", "minimum": 0, "description": "Use the next_offset returned by op=oura."},
            "bucket": {"type": "string", "enum": ["day", "week", "month"]},
            "pivot": {"type": "string", "description": "ISO date to compare around."},
            "drug": {"type": "string", "description": "Compare around this medication's start date instead."},
            "before_days": {"type": "integer", "minimum": 1, "maximum": 730},
            "after_days": {"type": "integer", "minimum": 1, "maximum": 730},
            "days": {"type": "integer", "minimum": 1, "description": "Window for sleep_timing, recovery or breathing_review. "
                     "Defaults to 28 for sleep_timing and recovery and 30 for breathing_review. "
                     "Sleep timing and breathing review allow up to 90 days. Recovery caps the window at 90 days."},
            "free_days": {"type": "array", "items": {"type": "string"},
                          "description": "Weekday names to treat as free days in sleep_timing, e.g. Saturday and Sunday."},
        }, required=["op"]),
    },
    {
        "name": "caduceus_capture",
        "description": (
            "Adds meds, notes, DNA, health, lab report files; never open such files yourself. "  # all that Hermes shows before the tool is loaded: one sentence, 80 characters
            "Adds to and manages the user's Caduceus vault. op=import copies a file into the vault and imports it in "
            "the background: 23andMe or AncestryDNA raw data (.zip or .txt), a Promethease report (.zip), an "
            "Apple Health export.zip (including its clinical records), FHIR JSON, or a Health Auto Export JSON export; pass its absolute path. "
            "op=sync reads new data from Conduit, EVA01 Connect (main conversation only), listed phone apps, Oura "
            "(when connected) or Health Auto Export (when its MCP server is allowed), and returns "
            "counts only. Use source to choose one or sync all configured sources. op=status shows import progress. "
            "op=medication records a medication start, dose change or stop: show "
            "the user the details and set confirm=true only after they agree. op=journal stores a note. "
            "op=allergy (an allergy or intolerance) and op=procedure (a past operation or procedure) record what the user "
            "says about themselves, with name, date if known, and the same preview and confirm=true step; use these, not "
            "op=journal. ref corrects an entry the user added and keeps the earlier version; undo=true puts that back. You can't remove one: remove=true gives the command the user types. "
            "op=lab_report reads a laboratory report (PDF or photo, by path) when the user has switched it on: it returns the lines "
            "to check and saves nothing until the user agrees. "
            "op=consent records only an answer the user gave in this conversation; never infer one. "
            "It never changes visibility; omit answer to read remembered answers. op=phenotype records the user's "
            "confirmation or correction about a marker or trait, in their own words. "
            "op=watch_run runs the research watch now. op=settings shows privacy settings and whether clinical replay is needed. op=replay re-reads stored clinical files locally to recover missing records; returns counts. op=brief writes a "
            "local HTML health brief with charts, an optional specialty and the user's questions. "
            "op=sources lists imported files. " + NEVER_READ
        ),
        "parameters": _obj({
            "op": {"type": "string", "enum": [
                "import", "sync", "status", "medication", "journal", "watch_run", "settings", "brief", "sources",
                "consent", "phenotype", "session_plan", "replay", "allergy", "procedure", "lab_report"]},
            "max_items": {"type": "integer", "minimum": 1, "maximum": 25, "default": 8},
            "path": {"type": "string", "description": "Absolute path of the file to import."},
            "source": {"type": "string", "enum": ["hae", "conduit", "eva01", "phone", "oura", "all"],
                       "description": "For op=sync. Omit or use all to use your configured health sources."},
            "run_id": {"type": "integer"},
            "drug": STR,
            "brand": STR,
            "event": {"type": "string", "enum": ["start", "dose_change", "stop"]},
            "dose": STR,
            "date": {"type": "string", "description": "ISO date. For op=allergy and op=procedure a year or a month is "
                     "enough (2019 or 2019-05); leave it out when unknown."},
            "approximate": {"type": "boolean", "description": "The date is the user's rough estimate."},
            "name": {"type": "string", "maxLength": 200, "description": "The substance (op=allergy) or the operation "
                     "(op=procedure), as the user says it."},
            "allergy_type": {"type": "string", "enum": ["allergy", "intolerance"]},
            "allergen": {"type": "string", "enum": ["food", "medication", "environment"]},
            "reaction": {"type": "string", "maxLength": 200},
            "body_site": {"type": "string", "maxLength": 200},
            "ref": {"type": "string", "description": "An allergy or procedure entry the user added, from caduceus_search, or the ref of a lab report."},
            "remove": {"type": "boolean"},
            "undo": {"type": "boolean", "description": "op=allergy or procedure with ref: put back what the entry said before its last correction."},
            "rows": {"type": "array", "maxItems": 400, "description": "op=lab_report: your own reading of the pictures, exactly as printed, "
                     "made before you see the Mac's.", "items": {"type": "object", "properties": {
                         "page": {"type": "integer"}, "name": STR, "value": STR, "unit": STR, "range": STR, "flag": STR,
                         "specimen": {"type": "string", "description": "Only if a heading above it says so, such as Urinalysis: urine."}},
                         "required": ["name", "value"]}},
            "checked": {"type": "array", "items": {"type": "integer"}, "description": "op=lab_report: lines the user compared with the report."},
            "skip": {"type": "array", "items": {"type": "integer"}, "description": "op=lab_report: lines the user does not want saved."},
            "decimal_sign": {"type": "string", "enum": [".", ","], "description": "op=lab_report: the sign before the decimals in this report, as the "
                             "user says. With a comma, 1.250 is 1250."},
            "fixes": {"type": "array", "description": "op=lab_report: the user's corrections, numbers with the decimal sign of the report.", "items": {"type": "object", "properties": {
                "line": {"type": "integer"}, "name": STR, "value": STR, "unit": STR, "range": STR, "flag": STR,
                "specimen": {"type": "string", "description": "What the user says it is from: blood, urine, stool ..."}}, "required": ["line"]}},
            "text": STR,
            "topics": STRS,
            "confirm": {"type": "boolean"},
            "category": {"type": "string", "enum": ["alzheimers", "cancer_risk", "carrier", "mental_health", "reproductive"]},
            "answer": {"type": "string", "enum": ["yes", "no", "ask_later", "clear"]},
            "marker": {"type": "string", "description": "rs/i/gs id, known pack gene or derived-call name."},
            "trait": {"type": "string", "maxLength": 200},
            "stance": {"type": "string", "enum": ["confirms", "refutes", "unsure"]},
            "specialty": {"type": "string", "description": "Brief specialty; default general. Unknown values list valid specialties."},
            "questions": {"type": "array", "maxItems": 10, "items": {"type": "string", "maxLength": 500}},
        }, required=["op"]),
    },
)


class ToolError(Exception):
    """A user-facing error: bad input, missing data, or a feature not imported yet."""


def _refresh(ctx, name, args, session_id):
    """Notes from the sync before an answer (off by default). It never costs the answer itself."""
    try:
        from . import fresh

        return fresh.refresh(ctx, name, args, session_id)
    except Exception:
        LOG.exception("caduceus could not check how old the synced data is")
        return []


def make_handler(name: str, ctx):
    def handle(args, session_id=None, **_kw) -> str:
        try:
            from . import ops

            args = args if isinstance(args, dict) else {}
            notes = _refresh(ctx, name, args, session_id)
            payload = ops.dispatch(ctx, name, args, session_id=session_id)
            if notes and isinstance(payload, dict):
                payload["notes"] = [*payload.get("notes", ()), *notes]
        except ToolError as exc:
            payload = {"error": str(exc)}
        except Exception as exc:  # never crash the agent loop
            LOG.exception("caduceus tool %s failed", name)
            payload = {"error": f"internal error ({type(exc).__name__}); see the gateway log"}
        return json.dumps(payload, ensure_ascii=False, default=str)

    return handle


def command(ctx, raw) -> str:
    try:
        from . import ops

        return ops.command(ctx, str(raw or ""))
    except Exception as exc:
        LOG.exception("/caduceus failed")
        return f"Caduceus error: {type(exc).__name__}. See the gateway log."
