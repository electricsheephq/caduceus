"""Tool operations: the glue between the four tools and the core and lane modules (orchestrator-owned).

Every result is filtered through the privacy policy; withheld items are counted, never described. The agent can
read the privacy settings but never change them: only the user can, with ``/caduceus`` or the config file.
"""
from __future__ import annotations

import dataclasses
import importlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from collections import Counter
from contextlib import ExitStack, closing
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

from .core import jobs, search as search_index, sources
from .core.contracts import ImportResult, SourceKind
from .core.db import open_samples, open_vault, write_txn
from .core.paths import check_user_path, data_dir, reports_dir, samples_path, vault_path
from .core.policy import (DEFAULTS, MARKER_CATEGORY, SENSITIVE, Category, Policy, allowed, categorize,
                          hidden_sensitive, medication_category, text_visible, visible)
from .health import oura_auth, oura_ext
from .health import oura_metrics, oura_views
from .tools import MEDICATION_RULE, ToolError

_CONFIG_DEFAULTS = {**DEFAULTS, **oura_auth.DEFAULTS, "hae_mcp_server": "health-auto-export", "hae_backfill_days": 90,
                    "conduit_backfill_days": 365, "eva01_backfill_days": 365,
                    "phone_apps": [], "phone_backfill_days": 365,
                    "sync_sources": ["auto"], "source_preference": [],
                    "checkin_signal": False, "refresh_after_hours": 0, "lab_reports": "off"}

IMPORT_WAIT_S = 45.0       # Hermes cuts a tool call off at 420 s; imports keep going in the background
WATCH_WAIT_S = 300.0
ROLLUP_WAIT_S = 20.0       # the one-time rebuild after an update; most vaults finish well inside this
REBUILD_RETRY_S = 600.0    # after a failed rebuild, reads use the stored rollups this long before it is tried again
_rebuild_failed_at: float | None = None
_REBUILDING = ("Caduceus is rebuilding its daily health summaries from the samples already stored. This happens once, "
               "after an update. Until it finishes, lean mass, protein and waist may be missing. Ask again in a minute.")
_REBUILD_FAILED = ("Caduceus could not rebuild its daily health summaries after an update, so lean mass, protein and "
                   "waist may be missing. It tries again in a few minutes.")
_BRIEF_NOTES = {
    _REBUILDING: ("The daily health summaries were still being rebuilt after an update, so this brief may lack lean mass, "
                  "protein and waist. Write it again in a minute."),
    _REBUILD_FAILED: ("The daily health summaries could not be rebuilt after an update, so this brief may lack lean mass, "
                      "protein and waist."),
}
_RSID = re.compile(r"^rs\d+$", re.I)
_GENE = re.compile(r"^[A-Z0-9-]{2,15}$")
_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")
_LOINC = re.compile(r"^\d{1,7}-\d$")
_SENSITIVE_MARKERS = MARKER_CATEGORY  # APOE and the BRCA founder variants keep fixed categories
CHIP_LIMITS = ("Consumer DNA chips test common variants; rare variants can be missed or miscalled. A clinical test "
               "confirms anything important.")
GUIDANCE = MEDICATION_RULE


# ---------------------------------------------------------------- settings, connections, helpers

def _cfg(ctx, key, default=None):
    try:
        value = ctx.get_config(key, None)
    except Exception:
        value = None
    return _CONFIG_DEFAULTS.get(key, default) if value is None else value


def policy_for(ctx) -> Policy:
    return Policy.from_settings(lambda key, default: _cfg(ctx, key, default))


def _preference(ctx):
    return _need("health.trends", "parse_preference")(_cfg(ctx, "source_preference"))


class _Store:
    """Opens the vault (and samples on demand) for one tool call and closes them after."""

    def __init__(self, *, include_vault=True):
        self._stack = ExitStack()
        self._include_vault = include_vault
        self.vault = None
        self._samples = None

    @property
    def samples(self):
        if self._samples is None:
            self._samples = self._stack.enter_context(closing(open_samples()))
        return self._samples

    def __enter__(self):
        try:
            self._stack.enter_context(jobs.preparing())
            if self._include_vault:
                self.vault = self._stack.enter_context(closing(open_vault()))
        except BaseException:
            self._stack.close()
            raise
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)


def _need(module: str, name: str):
    """Import a lane module lazily; a missing one is a clear error, not a crash."""
    try:
        mod = importlib.import_module(f"{__package__}.{module}")
        return getattr(mod, name)
    except (ImportError, AttributeError) as exc:
        raise ToolError(f"{module}.{name} is not available in this build ({type(exc).__name__})") from exc


def _date(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ToolError(f"{field} must be an ISO date like 2026-05-01") from exc


def _withheld(count: int) -> dict:
    return {"withheld": count, "withheld_note": "hidden by your privacy settings"} if count else {}


def _int(args: dict, key: str, default: int, low: int, high: int, *, clamp_high=False) -> int:
    """A whole-number argument within its schema bounds, or a clear error (never an internal one)."""
    value = args.get(key)
    if value in (None, ""):
        return default
    if isinstance(value, bool):
        raise ToolError(f"{key} must be a whole number")
    try:
        number = int(value)
        if isinstance(value, float) and value != number:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ToolError(f"{key} must be a whole number") from None
    if clamp_high:
        number = min(number, high)
    if not low <= number <= high:
        raise ToolError(f"{key} must be between {low} and {high}")
    return number

def _float(args: dict, key: str) -> float | None:
    value = args.get(key)
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ToolError(f"{key} must be a number") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise ToolError(f"{key} must be a finite number")
    return number

REPUTES = ("good", "bad", "neutral")


def _repute_out(value) -> str:
    """The one spelling results use, which is also what op=filter accepts: good, bad or neutral."""
    text = str(value or "").strip().lower()
    return text if text in ("good", "bad") else "neutral"


def _repute_arg(args: dict) -> str | None:
    """The repute filter, in any casing; an unknown value is an error, never an unfiltered list."""
    value = args.get("repute")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or value.strip().lower() not in REPUTES:
        raise ToolError("repute must be good, bad or neutral")
    return value.strip().lower()


def _strings(args: dict, key: str) -> list[str]:
    """A list-of-strings argument; one string is taken as a one-item list."""
    value = args.get(key)
    if value in (None, ""):
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ToolError(f"{key} must be a list of strings")
    return list(value)

def medication_visible(policy, category, *, text="") -> bool:
    """A medication needs its base/stored categories and every sensitive topic in its words to be visible."""
    return (visible(policy, category or Category.MEDICATION, kind="medication")
            and text_visible(policy, text))


def _file_url(path) -> dict:
    path = path.resolve()
    return {"path": str(path), "file_url": path.as_uri()}


def _count(conn, sql: str):
    try:
        return conn.execute(sql).fetchone()[0]
    except sqlite3.OperationalError:  # a table from a module this build does not have
        return None


# ---------------------------------------------------------------- dispatch

def dispatch(ctx, tool: str, args: dict, *, session_id=None) -> dict:
    handlers = {
        "caduceus_search": search_tool, "caduceus_genome": genome_tool,
        "caduceus_trend": trend_tool, "caduceus_capture": capture_tool,
    }
    if tool not in handlers:
        raise ToolError(f"unknown tool {tool}")
    if tool == "caduceus_capture" and args.get("op") == "sync":
        return _bound_sync(ctx, args, session_id)
    return handlers[tool](ctx, args)


def _bound_sync(ctx, args, session_id=None):
    """Every sync entry: the frozen _sync reaches Conduit through this call's plugin ctx."""
    from .health import conduit, eva01

    bound = conduit.bind_context(ctx)
    bound_eva01 = eva01.bind_context(ctx)
    try:
        return _sync(ctx, args, session_id)
    finally:
        eva01.unbind_context(bound_eva01)
        conduit.unbind_context(bound)


# ---------------------------------------------------------------- caduceus_search

def _history_source(vault, kind, ref) -> dict:
    """Where an allergy or operation came from: ``fhir`` (imported records) or ``user``."""
    if kind not in ("allergy", "procedure"):
        return {}
    row = vault.execute("SELECT source, source_id FROM health_history WHERE id=?", (ref.partition(":")[2],)).fetchone()
    return dict(row) if row is not None else {}


def _earlier_versions(vault, policy, kind, ref) -> dict:
    """What the user's own allergy or operation said before it was corrected."""
    from .health import history

    row = vault.execute("SELECT * FROM health_history WHERE id=?", (ref.partition(":")[2],)).fetchone() if kind in (
        "allergy", "procedure") else None
    old = [{**_history_entry(kind, v["name"], v["occurred"], v["details"]), "recorded": v["recorded"]}
           for v in (history.earlier(row) if row is not None and history.shown(policy, row) else [])]  # it may just have changed
    return {"earlier_versions": old} if old else {}


def search_tool(ctx, args: dict) -> dict:
    policy = policy_for(ctx)
    limit = _int(args, "limit", 8, 1, 25)
    kinds = _strings(args, "kinds")
    with _Store() as store:
        def allow_record(row):
            if row["kind"] == "phenotype":
                note = store.vault.execute("SELECT * FROM phenotype_note WHERE id=?", (row["ref"],)).fetchone()
                return note is not None and _phenotype_visible(store.vault, policy, note)
            if row["kind"] == "medication":
                # User search documents omit notes; check the stored words without changing the index format.
                key = str(row["ref"]).removeprefix("user:")
                med = store.vault.execute("SELECT * FROM medication_event WHERE id=?", (key,)).fetchone()
                if med is not None:
                    return medication_visible(policy, med["category"], text=search_index.medication_text(store.vault, med))
            return True

        if args.get("ref"):
            record = search_index.fetch(store.vault, str(args["ref"]), policy=policy, allow=allow_record)
            if record is None:
                raise ToolError("no record with that ref")
            if record.get("kind") == "medication":
                record["guidance"] = GUIDANCE
            record.update(_history_source(store.vault, record.get("kind"), record["ref"]))
            record.update(_earlier_versions(store.vault, policy, record.get("kind"), record["ref"]))
            return record
        query = str(args.get("query") or "").strip()
        listed = [k for k in kinds if k in search_index.KINDS]
        if query:
            found = search_index.search(store.vault, query, policy=policy, kinds=kinds, limit=limit, allow=allow_record)
        elif listed:
            found = search_index.browse(store.vault, policy=policy, kinds=listed, limit=limit, allow=allow_record)
        elif kinds:  # an unknown kind must not read as "you have none"
            raise ToolError("unknown kinds; use one of: " + ", ".join(search_index.KINDS))
        else:
            raise ToolError("give a query, or a ref to fetch")
        for item in found["results"]:
            item.update(_history_source(store.vault, item["kind"], item["ref"]))
        left_out = [_need("health.fhir", "left_out")(store.vault, policy, resource) for kind, resource in (
            ("allergy", "AllergyIntolerance"), ("procedure", "Procedure")) if kind in listed]
        unread = ((not listed and not found["results"] or {"allergy", "procedure"} & set(listed))
                  and _need("health.replay", "pending")(store.vault))
    out = {"query": query, "results": found["results"], "match": found.get("match")}
    out.update(_withheld(found["withheld"]))
    if not query:
        out["scope_note"] = f"This lists your recorded {', '.join(listed)}, newest first, up to {limit}."
    elif found["results"]:
        out["scope_note"] = ('These results match your query; they are not a complete list. To list every medication, '
                             'call caduceus_search with kinds=["medication"] and no query.')
    if any(item["kind"] == "medication" for item in found["results"]):
        out["guidance"] = GUIDANCE
    if found.get("not_listed"):
        out["not_listed"] = found["not_listed"]
    if not found["results"]:
        out["note"] = "Nothing matched. Try fewer or different words, or import more data."
    if any(left_out):
        out["note"] = " ".join(filter(None, (out.get("note"), *left_out)))
    if unread:
        out["note"] = " ".join(filter(None, (out.get("note"), _need("health.replay", "UNREAD"),
                                            "Offer caduceus_capture op=replay to read them.")))
    return out


# ---------------------------------------------------------------- caduceus_genome

def _get_calls(conn, markers):
    get_calls = _need("genome.calls", "get_calls")
    no_callset = _need("genome.calls", "NoCallset")
    try:
        return get_calls(conn, markers)
    except no_callset as exc:
        raise ToolError("no DNA raw data is imported yet: import a 23andMe or AncestryDNA file first") from exc


def _marker_category(vault, marker: str, *, categories=None) -> str:
    """The most sensitive category any variant-report record gives this marker (APOE markers are fixed)."""
    if marker.lower() in _SENSITIVE_MARKERS:
        return _SENSITIVE_MARKERS[marker.lower()].value
    if categories is not None:
        row = {"category": categories[marker.lower()]} if marker.lower() in categories else None
    else:
        sensitive = sorted(c.value for c in SENSITIVE)
        row = vault.execute(
            "SELECT category FROM annotation_snapshot WHERE marker=? COLLATE NOCASE AND kind IN ('snp','genoset') "
            f"ORDER BY category IN ({','.join('?' * len(sensitive))}) DESC, id DESC LIMIT 1",
            (marker, *sensitive),
        ).fetchone()
    if row:
        return row["category"]
    if marker.upper() in {name for name, _ in _need("knowledge.pack", "DERIVED_MARKERS")}:
        return categorize(genes=[marker.upper()], default=Category.PGX).value
    return Category.GENERAL.value


@lru_cache(maxsize=1)
def _marker_genes():
    """Reverse index of the pack and derived definitions, built on first use (never at registration)."""
    genes = {}
    for entry in _pack().entries:
        for marker in entry["markers"]:
            genes.setdefault(marker["rsid"].lower(), set()).add(entry["gene"])
    for gene, markers in _need("knowledge.pack", "DERIVED_MARKERS"):
        for marker, *_ in markers:
            genes.setdefault(marker.lower(), set()).add(gene)
    return genes


def _marker_visible(vault, policy, marker, *, categories=None):
    genes = _marker_genes().get(marker.lower(), ())
    if marker.lower() in _phenotype_gene_names():
        genes = (marker.upper(),)
    return (allowed(policy, _marker_category(vault, marker, categories=categories))
            and all(allowed(policy, categorize(genes=[gene], default=Category.PGX))
                    for gene in genes))


def _derived_visible(vault, policy, row, *, categories=None):
    return (allowed(policy, row.get("category", Category.PGX))
            and all(_marker_visible(vault, policy, marker, categories=categories) for marker in row.get("basis", {})))


def _phenotype_markers(vault, marker):
    """Use lookup's resolution; without a complete callset, retain every known alias target for privacy."""
    if not marker:
        return ()
    marker = marker.lower()
    try:
        call = _need("genome.calls", "get_calls")(vault, [marker])[marker]
    except _need("genome.calls", "NoCallset"):
        call = None
    if call is not None and call.resolved_marker:
        return tuple(dict.fromkeys((marker, call.resolved_marker.lower())))
    if call is not None and call.state.value != "unresolved":
        return (marker,)
    aliases = [r[0].strip().lower() for r in vault.execute(
        "SELECT marker FROM marker_alias WHERE alias=? COLLATE NOCASE ORDER BY marker", (marker,))]
    return tuple(dict.fromkeys((marker, *aliases)))


def _phenotype_gene_names():
    return {gene.lower() for genes in _marker_genes().values() for gene in genes}


def _phenotype_visible(vault, policy, row, *, categories=None):
    # The stored category is the marker's when it is sensitive; every topic named in the note's own words
    # is checked here too, and the marker itself must still be visible.
    return (visible(policy, row["category"], kind="phenotype")
            and text_visible(policy, row["trait"] or "", row["text"] or "")
            and all(_marker_visible(vault, policy, marker, categories=categories)
                    for marker in _phenotype_markers(vault, row["marker"])))


def _phenotype_names(vault, *markers):
    """The markers plus every alias recorded for them, so a note saved under an alias attaches to its marker."""
    names = [m.strip().lower() for m in markers if m]
    names += [r[0].strip().lower() for m in list(names) for r in vault.execute(
        "SELECT alias FROM marker_alias WHERE marker=? COLLATE NOCASE", (m,))]
    return tuple(dict.fromkeys(names))


def _phenotype_rows(vault, markers):
    return vault.execute(
        "SELECT * FROM phenotype_note WHERE marker COLLATE NOCASE IN (" + ",".join("?" for _ in markers) +
        ") ORDER BY created_at DESC,id DESC", tuple(markers)).fetchall()


def _phenotype_notes(vault, policy, rows):
    shown = [r for r in rows if _phenotype_visible(vault, policy, r)]
    return ([{"id": r["id"], "stance": r["stance"], "trait": r["trait"], "text": r["text"],
              "date": r["created_at"]} for r in shown], len(rows) - len(shown))


def _snapshot_rows(vault, where: str, params=(), limit=50):
    return vault.execute(
        "SELECT id, marker, title, geno, magnitude, repute, summary, genes_json, category, kind "
        f"FROM annotation_snapshot WHERE kind IN ('snp','genoset') AND {where} "
        "ORDER BY magnitude DESC, id LIMIT ?", (*params, limit)
    ).fetchall()


def _snapshot_dict(row) -> dict:
    try:
        genes = json.loads(row["genes_json"] or "[]")
    except ValueError:
        genes = []
    return {
        "marker": row["marker"] or row["title"], "your_genotype": row["geno"], "magnitude": row["magnitude"],
        "repute": _repute_out(row["repute"]), "summary": row["summary"], "genes": genes,
        "category": row["category"], "source": "your variant report (SNPedia text, CC BY-NC-SA 3.0)",
    }


def _lookup(store, policy, markers) -> dict:
    wanted = list(dict.fromkeys(m.strip() for m in markers if isinstance(m, str) and m.strip()))[:50]
    if not wanted:
        raise ToolError("give one or more rsids")
    calls = _get_calls(store.vault, wanted)
    results, withheld = [], 0
    for name in wanted:
        call = calls.get(name)
        key = call.resolved_marker if call is not None and call.resolved_marker else name
        phenotype_rows = _phenotype_rows(store.vault, _phenotype_names(store.vault, key, name))
        if not (_marker_visible(store.vault, policy, key) and _marker_visible(store.vault, policy, name)):
            withheld += 1 + len(phenotype_rows)
            continue
        entry = call.as_dict() if call is not None else {"marker": name, "state": "not_on_chip"}
        notes = [_snapshot_dict(r) for r in _snapshot_rows(store.vault, "marker=? COLLATE NOCASE", (key,), 5)
                 if allowed(policy, r["category"])]
        entry["annotations"] = notes
        phenotype_notes, hidden_notes = _phenotype_notes(store.vault, policy, phenotype_rows)
        withheld += hidden_notes
        if phenotype_notes:
            entry["phenotype_notes"] = phenotype_notes
        results.append(entry)
    return {"results": results, "limits": [CHIP_LIMITS], **_withheld(withheld)}


def _pack():
    return _need("knowledge.pack", "load_pack")()


def _pack_rsids(pack) -> list[str]:
    """Every rsID the knowledge pack mentions, found by walking it (the pack's own shape may change)."""
    seen: set[str] = set()

    def walk(obj, depth=0):
        if depth > 12:
            return
        if isinstance(obj, str):
            if _RSID.match(obj):
                seen.add(obj.lower())
        elif isinstance(obj, dict):
            for key, value in obj.items():
                walk(key, depth + 1)
                walk(value, depth + 1)
        elif isinstance(obj, (list, tuple, set, frozenset)):
            for value in obj:
                walk(value, depth + 1)
        elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
            for f in dataclasses.fields(obj):
                walk(getattr(obj, f.name), depth + 1)
        elif hasattr(obj, "__dict__"):
            walk(vars(obj), depth + 1)

    walk(pack)
    return sorted(seen)


def _pack_calls(vault):
    """The knowledge pack, and the user's calls for every marker it knows plus APOE (matched locally)."""
    pack = _pack()
    return pack, _get_calls(vault, sorted(set(_pack_rsids(pack)) | set(_SENSITIVE_MARKERS)))


def _pgx_entry_visible(vault, policy, entry, *, categories=None):
    return (allowed(policy, entry.get("category", categorize(genes=[entry["gene"]], default=Category.PGX)))
            and all(_marker_visible(vault, policy, marker["rsid"], categories=categories)
                    for marker in entry.get("markers", ())))


def _pgx(pack, drug: str, calls, policy, *, vault) -> dict:
    """Gene–drug entries for *drug*, filtered by the policy, with the user's own genotypes beside each marker."""
    result = _need("knowledge.pack", "pgx_check")(pack, drug, calls)
    entries = list(result.get("entries") or [])
    shown = [e for e in entries if _pgx_entry_visible(vault, policy, e)]
    for entry in shown:
        mine = {}
        for marker in entry.get("markers") or ():
            rsid = marker.get("rsid") if isinstance(marker, dict) else None
            call = calls.get(rsid) if rsid else None
            if call is not None:
                mine[rsid] = call.genotype if call.genotype else call.state.value
        entry["your_genotypes"] = mine
    return {**result, "entries": shown, **_withheld(len(entries) - len(shown))}


def _lane(fn, *args, **kwargs):
    """Call a lane function; its ValueErrors are input problems (an unknown metric, a bad window)."""
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


_GENOME_OPS = ("lookup", "gene", "pgx", "derived", "summary", "filter", "report")


def _callset_warning(vault):
    active = next((c for c in _need("genome.calls", "callsets")(vault) if c["complete"]), None)
    if active and any(c.get("same_person") is False for c in json.loads(active["comparison_json"])):
        file = vault.execute("SELECT original_name FROM source_artifact WHERE id=?",
                             (active["source_id"],)).fetchone()[0]
        return {"warning": ("Your vault holds DNA files from more than one person. "
                            f"These results come from the newest file, {file}.")}
    return {}


def genome_tool(ctx, args: dict) -> dict:
    op = args.get("op")
    if op not in _GENOME_OPS:
        raise ToolError("op must be one of " + ", ".join(_GENOME_OPS))
    policy = policy_for(ctx)
    with _Store() as store:
        warning = _callset_warning(store.vault) if op in ("lookup", "gene", "pgx", "derived", "summary") else {}
        if op == "lookup":
            return {**_lookup(store, policy, _strings(args, "rsids")), **warning}
        if op == "gene":
            gene = str(args.get("gene") or "").strip().upper()
            if not _GENE.match(gene):
                raise ToolError("give a gene symbol such as GLP1R")
            gene_rows = _phenotype_rows(store.vault, (gene,))
            if not allowed(policy, categorize(genes=[gene])):
                return {"gene": gene, "results": [], **_withheld(1 + len(gene_rows)), **warning}
            rows = _snapshot_rows(store.vault, "genes_json LIKE ?", (f'%"{gene}"%',), _int(args, "limit", 40, 1, 100))
            pack = _pack()
            definitions = _need("knowledge.pack", "DERIVED_MARKERS")
            derived_markers = [m[0] for name, ms in definitions if name == gene for m in ms]
            pack_markers = [m["rsid"] for e in pack.entries if e["gene"] == gene for m in e["markers"]]
            report_markers = [r["marker"] for r in rows if r["marker"]]
            markers = list(dict.fromkeys(derived_markers + pack_markers + report_markers))
            if (derived_markers or pack_markers) and not allowed(policy, categorize(genes=[gene], default=Category.PGX)):
                return {"gene": gene, "results": [], **_withheld(1 + len(gene_rows)), **warning}
            gene_notes, hidden_notes = _phenotype_notes(store.vault, policy, gene_rows)
            named_notes = {"phenotype_notes": gene_notes} if gene_notes else {}
            if not markers:
                return {"gene": gene, "results": [], "note": "No markers for this gene in your variant report.",
                        **named_notes, **_withheld(hidden_notes), **warning}
            derived = next((d for d in _need("knowledge.pack", "derive")(
                pack, _get_calls(store.vault, derived_markers)) if d["name"] == gene), None) if derived_markers else None
            result = {"gene": gene, **named_notes}
            hidden = hidden_notes
            if derived is not None:
                if _derived_visible(store.vault, policy, derived):
                    result["derived"] = derived
                else:
                    hidden += 1
            result.update(_lookup(store, policy, markers))
            if hidden:
                result.update(_withheld(result.get("withheld", 0) + hidden))
            if (set(derived_markers) | set(pack_markers)) - set(report_markers):
                result["note"] = ("Includes markers from the built-in knowledge pack or derived-call definitions "
                                  "that have no rows in your variant report.")
            return {**result, **warning}
        if op == "pgx":
            drug = str(args.get("drug") or "").strip()
            if not drug:
                raise ToolError("give a drug name")
            if not allowed(policy, Category.PGX):
                return {"drug": drug, **_withheld(1), **warning}
            pack, calls = _pack_calls(store.vault)
            return {**_pgx(pack, drug, calls, policy, vault=store.vault), **warning}
        if op == "derived":
            pack, calls = _pack_calls(store.vault)
            derived = _need("knowledge.pack", "derive")(pack, calls)
            shown = [d for d in derived if _derived_visible(store.vault, policy, d)]
            return {"derived": shown, "limits": [CHIP_LIMITS], **_withheld(len(derived) - len(shown)),
                    **warning}
        if op == "summary":
            return {**_genome_summary(store, policy), **warning}
        if op == "filter":
            return _filter(store, policy, args)
        try:
            path = _need("genome.report", "build_report")(store.vault, reports_dir(), policy=policy)
        except ValueError as exc:  # no report imported yet, and similar input problems
            raise ToolError(str(exc)) from exc
        return {**_file_url(path), "note": "Your variant report was rebuilt on this machine. Open it in a browser."}


def _filter(store, policy, args) -> dict:
    where, params = ["1=1"], []
    minimum = _float(args, "min_magnitude")
    if minimum is not None:
        where.append("magnitude >= ?")
        params.append(minimum)
    repute = _repute_arg(args)
    if repute in ("good", "bad"):
        where.append("lower(trim(repute)) = ?")
        params.append(repute)
    elif repute == "neutral":  # exactly the rows that results show as neutral
        where.append("(repute IS NULL OR lower(trim(repute)) NOT IN ('good', 'bad'))")
    if args.get("topic"):
        where.append("(record_json LIKE ? OR summary LIKE ?)")
        params += [f"%{args['topic']}%"] * 2
    rows = _snapshot_rows(store.vault, " AND ".join(where), params, _int(args, "limit", 30, 1, 100))
    shown = [_snapshot_dict(r) for r in rows if allowed(policy, r["category"])]
    return {"results": shown, "limits": [CHIP_LIMITS], **_withheld(len(rows) - len(shown))}


def _genome_summary(store, policy) -> dict:
    vault = store.vault
    callsets = [dict(r) for r in vault.execute(
        "SELECT c.id, c.vendor, c.chip_version, c.build, c.marker_count, c.comparison_json, "
        "s.original_name AS file, s.added_at "
        "FROM callset c JOIN source_artifact s ON s.id=c.source_id ORDER BY c.id DESC")]
    for callset in callsets:
        callset["comparisons"] = json.loads(callset.pop("comparison_json"))
    records = vault.execute("SELECT count(*) FROM annotation_snapshot WHERE kind IN ('snp','genoset')").fetchone()[0]
    top = _snapshot_rows(vault, "magnitude >= 3", (), 40)
    allowed_top = [r for r in top if allowed(policy, r["category"])]
    out = {"callsets": callsets, "variant_report_records": records,
           "top_findings": [_snapshot_dict(r) for r in allowed_top[:12]], "privacy_level": policy.level,
           "limits": [CHIP_LIMITS], **_withheld(len(top) - len(allowed_top))}
    if any(c["complete"] for c in _need("genome.calls", "callsets")(vault)):
        if not allowed(policy, Category.PGX):
            out.update(_withheld(out.get("withheld", 0) + 1))
        else:
            pack, calls = _pack_calls(vault)
            shown = [e for e in pack.entries if _pgx_entry_visible(vault, policy, e)]
            filtered = dataclasses.replace(pack, cpic=[e for e in pack.cpic if e in shown],
                                           glp1=[e for e in pack.glp1 if e in shown])
            result = _need("knowledge.pack", "profile")(filtered, calls)
            derived = result["derived"]
            result["derived"] = [d for d in derived if _derived_visible(vault, policy, d)]
            out["gene_drug_profile"] = result
            out.update(_withheld(out.get("withheld", 0) + len(pack.entries) - len(shown)
                                 + len(derived) - len(result["derived"])))
    if not callsets and not records:
        out["note"] = "Nothing imported yet. Use caduceus_capture op=import with the file's absolute path."
    return out


# ---------------------------------------------------------------- caduceus_trend

_SIGNAL_OPS = ("sleep_timing", "recovery", "strain", "breathing_review", "checkin")
_TREND_OPS = ("metrics", "series", "compare", "labs", "check", "scores", "tags", "oura", *_SIGNAL_OPS)


def canonical_drug(text) -> str | None:
    """The knowledge pack's name for a drug ("Ozempic 0.5 mg pen" -> "semaglutide"), when the pack is present."""
    try:
        return _need("knowledge.pack", "normalize_drug")(str(text or ""))
    except ToolError:
        return None


def glp1_drugs() -> frozenset[str]:
    """The knowledge pack's GLP-1 drugs by canonical name; empty without the pack."""
    try:
        pack = _need("knowledge.pack", "load_pack")()
    except ToolError:
        return frozenset()
    return frozenset(d for entry in pack.glp1 for d in entry.get("drugs") or ())


def display_drug(text) -> str:
    """A medication as written in the record, tidied for display: "ozempic (semaglutide) …" -> "Ozempic (semaglutide) …"."""
    text = " ".join(str(text or "").split())
    return text[:1].upper() + text[1:]


def short_drug(text) -> str:
    """The first word of a medication's name, for chart labels: "ozempic (semaglutide) 0.5 mg" -> "Ozempic"."""
    first = re.split(r"[\s(]", " ".join(str(text or "").split()), maxsplit=1)[0]
    return first[:1].upper() + first[1:]


def same_drug(asked: str, recorded: str) -> bool:
    """Whether a recorded medication (a record's free text, or a name the user confirmed) is the drug asked about."""
    asked_l, recorded_l = asked.strip().lower(), " ".join(str(recorded or "").split()).lower()
    if not asked_l or not recorded_l:
        return False
    canonical = canonical_drug(asked)
    if canonical and canonical == canonical_drug(recorded):
        return True
    words = set(re.findall(r"[a-z0-9-]+", recorded_l))
    return asked_l == recorded_l or (len(asked_l) >= 4 and (asked_l in words or (canonical or "") in words))


def _written(vault) -> set[str]:
    """The medication rows whose day is only when a prescription was written (``authoredOn``), not when it was first taken."""
    return {row[0] for row in vault.execute(
        "SELECT ref FROM search_doc WHERE kind='medication' AND ref NOT LIKE 'user:%' AND json_extract(body,'$.authoredOn') "
        "NOT NULL AND coalesce(json_extract(body,'$.effectivePeriod.start'),json_extract(body,'$.effectiveDateTime')) IS NULL")}


def _stopped(event) -> bool:
    return event["source"] == "fhir" and '"status": "stopped"' in (event.get("own_note", event["note"]) or "")


def _ended(event, events) -> bool:
    """A prescription the record calls stopped, without saying when."""
    return (_stopped(event) and
            not any(e["event"] == "stop" and e["drug"] == event["drug"] and e["occurred_on"] >= event["occurred_on"] for e in events))


def courses(vault, events) -> list[dict]:
    """The events in order, with repeat prescriptions of one name in one row: under ``renewed`` of the first, which takes
    the last one's status. Another strength or combination is another name, so no medicine is ever left out."""
    written, begun, found = _written(vault), {}, []
    for event in ({**event, "renewed": [], "own_note": event["note"]} for event in events):
        name = " ".join(event["drug"].casefold().split())
        first = begun.get(name)
        # A record that says "no longer taken" is not hidden under a start the user recorded.
        joins = first and (first["source"] == "fhir" or '"current": false' not in (event["note"] or ""))
        if event["event"] == "start" and joins and event["source"] == "fhir" and str(event["id"]) in written:
            first["renewed"].append(event)
            if first["source"] == "fhir":  # what the user said about their own start stays
                first["note"] = event["note"]
        else:
            found.append(event)
            if event["event"] == "start":
                begun[name] = event
        if event["event"] == "stop":  # the user stops a medicine, a record only its own prescription
            for other in [n for n in begun if n == name or event["source"] == "user" and same_drug(event["drug"], n)]:
                del begun[other]
        elif event["event"] == "start" and _ended(event, events):
            del begun[name]
    return found


def course_starts(vault, events) -> list[dict]:
    """When the courses of one medicine began, from its start and stop events: {"date", "renewals"}. A prescription written
    while another of any strength still runs continues the course. A name runs until its stop, or, if its last prescription
    was completed, for 400 days: a yearly renewal comes sooner, and two short cures are two courses."""
    written, taking, last, found = _written(vault), {}, {}, []  # taking: name -> since when; last: name -> its last start

    def over(name, day):
        event = last[name]
        return (str(event["id"]) in written and '"status": "completed"' in (event.get("own_note", event["note"]) or "") and
                bool(_ISO_DAY.match(event["occurred_on"]) and _ISO_DAY.match(day)) and
                (date.fromisoformat(day[:10]) - date.fromisoformat(event["occurred_on"][:10])).days > 400)

    # On one day a record's stop comes after the starts (a change of strength); the user's events keep their order.
    for event in sorted(events, key=lambda e: (e["occurred_on"] or "", e["event"] == "stop" and e["source"] == "fhir", e["id"])):
        name = " ".join(event["drug"].casefold().split())
        if event["event"] == "stop":
            again = taking.get(name, event["occurred_on"]) < event["occurred_on"] and any(
                e["event"] == "start" and e["drug"] == event["drug"] and e["occurred_on"] == event["occurred_on"] and
                str(e["id"]) in written and not _stopped(e) for e in events)  # one ended the day the next was written
            if event["source"] != "fhir":
                taking = {}
            elif not again:
                taking.pop(name, None)
        elif event["event"] == "start":
            taking = {other: since for other, since in taking.items() if not over(other, event["occurred_on"])}
            if name not in taking or str(last[name]["id"]) in written:  # a known start is not replaced by a prescription
                last[name] = event
            if taking and event["source"] == "fhir" and str(event["id"]) in written:
                found[-1]["renewals"].append(event["occurred_on"])
            else:
                found.append({"date": event["occurred_on"], "renewals": []})
            if _ended(event, events):
                taking.pop(name, None)
            else:
                taking.setdefault(name, event["occurred_on"])
    return found


def _drug_start(vault, drug: str, policy, others=None) -> tuple[date | None, int]:
    """The latest recorded start of *drug* (the current course when it was stopped and restarted), and how many
    matching starts the policy hid. A start the records give only to the month or year is no pivot."""
    rows = [r for r in vault.execute(
        "SELECT * FROM medication_event WHERE event IN ('start','stop') ORDER BY occurred_on,id")
        if same_drug(drug, r["drug"]) or same_drug(drug, r["brand"] or "")]
    seen = [dict(r) for r in rows if medication_visible(policy, r["category"], text=search_index.medication_text(vault, r))]
    shown = course_starts(vault, seen)
    starts = [c["date"] for c in shown if c["date"] and _ISO_DAY.match(c["date"])]
    hidden = sum(r["event"] == "start" for r in rows) - sum(r["event"] == "start" for r in seen)
    if starts and others is not None:
        others += [{"date": day, "renewal": i > 0} for c in shown for i, day in enumerate((c["date"], *c["renewals"]))
                   if day != starts[-1]]
    if starts:
        return date.fromisoformat(starts[-1][:10]), hidden
    if hidden:
        return None, hidden
    if shown:
        raise ToolError(f"the recorded start of {drug} has no day (only {shown[-1]['date']}): give a pivot date")
    raise ToolError(f"no start date recorded for {drug}: record it with caduceus_capture op=medication")


def _refresh_rollups(store, ctx=None) -> str | None:
    """Start the one-time rebuild when the stored rollups predate this calculation. It runs as a background job, so
    erase waits for it; its scan holds no writer lock, so other requests carry on and reads see the old rollups until
    the swap. Returns a note while it runs, or when it failed and waits before trying again."""
    if jobs.is_active("rollup-rebuild"):
        return _REBUILDING
    if jobs.any_active():  # an import builds its own rollups when it ends; try again on a later call
        return None
    try:
        stale = _need("health.trends", "rollups_stale")
        rebuild = _need("health.trends", "rebuild_rollups")
        preference, _ = _preference(ctx)
    except ToolError:  # no trends lane: nothing to rebuild (the brief leaves its trends out)
        return None
    if not stale(store.samples, preference):
        return None
    if _rebuild_failed_at is not None and time.monotonic() - _rebuild_failed_at < REBUILD_RETRY_S:
        return _REBUILD_FAILED  # the stored rollups stay in use; no rescan on every call

    def job():
        global _rebuild_failed_at
        try:
            samples = open_samples()
            try:
                if stale(samples, preference):  # another call's rebuild may have finished first
                    rebuild(samples, preference)
            finally:
                samples.close()
        except Exception:
            _rebuild_failed_at = time.monotonic()
            raise
        _rebuild_failed_at = None

    outcome = jobs.submit("rollup-rebuild", job, wait_s=ROLLUP_WAIT_S)
    if outcome["state"] == "error":
        return _REBUILD_FAILED
    return _REBUILDING if outcome["state"] in ("running", "busy") else None


def answer_notes(vault, samples, points, start, end, today) -> list[str]:
    """What a reader must know about the days and sources behind trend answers (shared with the brief). *points* maps
    each metric to its daily points from *start* to *end*."""
    from .health import trends

    unfinished, future, recent = set(), set(), {}
    tomorrow = (today + timedelta(days=1)).isoformat()  # may already be today where the user is
    for metric, rows in points.items():
        days = {row["day"] for row in rows if row["day"] >= today.isoformat()}
        if "sleep" in metric and datetime.now().hour >= 12:
            days.discard(today.isoformat())  # that night ended this morning
        future |= {day for day in days if day > tomorrow}
        unfinished |= days - future
        # A source is in use if it answered in the window or the 30 days before it; without a start, in the last 30 days.
        low = start or _date(max((row["day"] for row in rows if row["day"] <= tomorrow), default=str(today)), "day")
        low -= timedelta(days=min(30, low.toordinal() - 1))
        recent[metric] = str(low), trends._points(samples, metric, low, end)
    notes = [f"{day} is not over: its values are unfinished and can still change." for day in sorted(unfinished)]
    if future:
        notes.append(f"{len(future)} day{'s are' if len(future) > 1 else ' is'} dated after today, from {min(future)}: "
                     "the date in the source is probably wrong.")
    left_out, source_ids, apple = {}, set(), {}
    if any(metric in oura_metrics.NEW_METRICS and recent[metric][1] for metric in points):  # their documents are not in the sample table
        source_ids.update(row[0] for row in vault.execute("SELECT source_id FROM import_run WHERE parser='oura_sync'"))
    for metric, source_id, name, unit, last, apple_last, count in trends.stored_readings(
            samples, [metric for metric in points if metric in trends.METRICS], start, end):
        apple.setdefault(metric, {})[name] = apple_last or ""
        low, rows = recent[metric]
        if last >= low and any(name in row["sources"] and row["day"] > (apple_last or "") for row in rows):
            source_ids.add(source_id)  # up to apple_last, Apple Health may have answered under the same name
        if count:
            left_out[metric, unit] = left_out.get((metric, unit), 0) + count
    notes += [f"{count} {metric} reading{'s' if count > 1 else ''} left out: Caduceus cannot convert the unit "
              f"{(unit or '(none)')[:20]}." for (metric, unit), count in left_out.items()]
    for metric, names in apple.items():
        last = max(names.values())
        if last <= tomorrow and trends.METRICS[metric][2] != "mean" and any(
                row["day"] == last and any(names.get(name) == last for name in row["sources"]) for row in points[metric]):
            notes.append(f"Apple Health data for {metric} ends on {last}: the export may stop during that day.")
    kinds = {"sleep" if metric == "sleep_hours" else "metrics" for metric in points}
    return notes + _sync_notes(vault, source_ids, kinds, end)


def _sync_notes(vault, source_ids, kinds, end) -> list[str]:
    """One line per source whose latest sync failed or could not read everything. A sync that failed before it knew
    its device is stored under another source, so the newest sync of the same kind counts too."""
    marks = ",".join("?" * len(source_ids))
    rows = vault.execute(
        "WITH run AS (SELECT * FROM import_run WHERE parser GLOB '*_sync' AND status<>'running') "
        "SELECT r.parser,r.status,r.finished_at,r.counts_json,s.original_name FROM run r JOIN source_artifact s ON s.id=r.source_id "
        f"WHERE r.id IN (SELECT max(id) FROM run WHERE source_id IN ({marks}) GROUP BY source_id UNION "
        f"SELECT max(id) FROM run WHERE parser IN (SELECT parser FROM run WHERE source_id IN ({marks})) GROUP BY parser) "
        "ORDER BY r.id", (*source_ids, *source_ids))
    notes = []
    for parser, status, finished, counts, label in rows:
        counts = json.loads(counts or "{}")
        since = counts.get("since")
        unread = sum(counts.get(key, 0) for key in ("windows_failed", "windows_skipped", "windows_empty", "documents_skipped"))
        unreadable = set(counts.get("unreadable_kinds", ()))
        if unreadable and not unreadable & kinds and not (parser == "hae_sync" and unread):  # HAE windows name no kind
            status, unread = "succeeded", 0
        unread += sum(sum(counts.get("skip_reasons", {}).get(kind, {}).values()) for kind in kinds)
        if (status == "succeeded" and not unread) or (since and end and str(end) < since):
            continue
        outcome = {"succeeded": "could not read everything", "failed": "failed"}.get(status, "did not finish")
        notes.append(f"The last sync of {label} ({str(finished)[:10]}) {outcome}: days "
                     + (f"from {since} " if since else "") + "may be missing or out of date.")
    return notes


def trend_tool(ctx, args: dict) -> dict:
    op = args.get("op")
    if op not in _TREND_OPS:
        raise ToolError("op must be one of " + ", ".join(_TREND_OPS))
    policy = policy_for(ctx)
    if op in _SIGNAL_OPS:
        if not allowed(policy, Category.WELLNESS):
            return _withheld(1)
        return _signal_trend(ctx, args, policy)
    with _Store() as store:
        if op == "labs":
            lab = str(args.get("lab") or "").strip()
            if not lab:
                raise ToolError("give a lab name or LOINC code, e.g. HbA1c")
            return lab_series(store.vault, lab, policy, start=_date(args.get("start"), "start"),
                              end=_date(args.get("end"), "end"))
        if op == "metrics":
            result = _lane(_need("health.fhir", "clinical_series"), store.vault, policy=policy)
            withheld = result.pop("withheld", 0)
            note = None
            if allowed(policy, Category.WELLNESS):
                note = _refresh_rollups(store, ctx)
                result["metrics"] = _lane(_need("health.trends", "metrics"), store.samples)
                result["metrics"] = [row for row in result["metrics"] if row["metric"] not in oura_metrics.NEW_METRICS]
                with oura_ext.read_samples() as extension:
                    result["metrics"].extend(_lane(oura_metrics.metrics, extension))
                    if notes := oura_metrics.answer_notes(extension, "workout"):
                        result["notes"] = notes
            else:
                result["metrics"] = []
                withheld += 1
            from .fresh import _hours

            if result["metrics"] and _hours(ctx):
                result["notes"] = [*result.get("notes", ()), "This list shows what is stored and syncs nothing: newer data can "
                                   "exist. Before saying how far a metric reaches, ask op=series for it: a live source is synced "
                                   "first if its last sync is too old."]
            if note:
                result["rebuilding"] = note
            return {**result, **_withheld(withheld)}
        if not allowed(policy, Category.WELLNESS):
            return _withheld(1)
        if op == "scores":
            end = _date(args.get("to"), "to") or date.today()
            start = _date(args.get("from"), "from") or end - timedelta(days=30)
            if not 0 <= (end - start).days < 31:
                raise ToolError("Give an Oura score date range of at most 31 days, from earliest to latest.")
            base = _need("health.oura", "scores")(store.samples, start, end)
            try:
                with oura_ext.read_samples() as extension:
                    return oura_views.enrich_scores(extension, base, start, end, policy, args.get("show_comments") is True)
            except sqlite3.DatabaseError:
                return base
        if op in ("tags", "oura"):
            return _oura_trend(store, ctx, policy, args)
        metric = str(args.get("metric") or "").strip() if op != "check" else ""
        extended = metric in oura_metrics.NEW_METRICS
        note = None if extended else _refresh_rollups(store, ctx)
        if op == "check":
            result = _lane(_need("health.trends", "daily_check"), store.samples)
            today = date.fromisoformat(result["today"])
            first = today - timedelta(days=30)
            points = {row["metric"]: _need("health.trends", "_points")(store.samples, row["metric"], first, today)
                      for row in result["checked"]}
            notes = answer_notes(store.vault, store.samples, points, first, today, today)
            notes = [*notes, *_need("health.trends", "check_notes")(result["checked"], points, today)]
            return {**result, "notes": notes} if notes else result
        if not metric:
            raise ToolError("give a metric, e.g. weight; op=metrics lists them")
        if extended:
            _oura_samples_ready(store, ctx)
        extension = store._stack.enter_context(oura_ext.read_samples()) if extended else None
        drug = str(args.get("drug") or "").strip()
        if op == "series":
            end = _date(args.get("end"), "end")
            start = _date(args.get("start"), "start")
            result = _lane(_need("health.trends", "trend"), extension if extended else store.samples, metric,
                           start=start, end=end,
                           bucket=args.get("bucket") or "week")
            if metric == "heart_rate_oura":
                stats = {}
                for point in oura_metrics.points(extension, metric, start, end):
                    day = date.fromisoformat(point["day"])
                    if result["bucket"] == "week":
                        day -= timedelta(days=day.weekday())
                    elif result["bucket"] == "month":
                        day = day.replace(day=1)
                    minimum, maximum = stats.get(day.isoformat(), (point["min"], point["max"]))
                    stats[day.isoformat()] = min(minimum, point["min"]), max(maximum, point["max"])
                for point in result["points"]:
                    point["min"], point["max"] = stats[point["day"]]
        else:
            before_days, after_days = _int(args, "before_days", 28, 1, 730), _int(args, "after_days", None, 1, 730)
            pivot = _date(args.get("pivot"), "pivot")
            drug_pivot = pivot is None
            if drug_pivot:
                if not args.get("drug"):
                    raise ToolError("give a pivot date or a drug whose start date is recorded")
                pivot, hidden = _drug_start(store.vault, drug, policy, other_starts := [])
                if pivot is None:  # the drug's start is hidden: nothing about it, not even its date
                    result = {"metric": metric, **_withheld(hidden)}
                    if note:
                        result["rebuilding"] = note
                    return result
            explicit_after = after_days is not None
            if not explicit_after:
                if extended:
                    points = oura_metrics.points(extension, metric, pivot, date.today())
                    last = date.fromisoformat(points[-1]["day"]) if points else pivot
                    after_days = min(365, max(28, (last - pivot).days + 1))
                else:
                    after_days = default_after_days(store.samples, metric, pivot)
            result = _lane(_need("health.trends", "compare_windows"), extension if extended else store.samples,
                           metric, pivot=pivot,
                           before_days=before_days, after_days=after_days)
            result = {**result, "pivot": pivot.isoformat()}
            if drug_pivot:
                result.update(_withheld(hidden))  # a matching start the policy hides: counted, never described
                if other_starts:
                    result["other_starts"] = other_starts
            start, end = pivot - timedelta(days=before_days), pivot + timedelta(days=after_days - 1)
            if drug_pivot:
                result["next_step"] = (f"For gene–drug evidence about {drug}, "
                                       f"call caduceus_genome op=pgx drug={drug}.")
        points = _need("health.trends", "_points")(extension if extended else store.samples, metric, start, end)
        notes = answer_notes(store.vault, extension if extended else store.samples, {metric: points}, start, end, date.today())
        if notes:
            result["notes"] = notes
        if op == "compare" or drug:
            result["guidance"] = GUIDANCE
        if extended:
            first, last = oura_metrics.data_range(extension, metric)
            if notes := oura_metrics.answer_notes(extension, oura_metrics.collection_of(metric), start, end):
                result.setdefault("notes", []).extend(notes)
        else:
            days = [point["day"] for point in _need("health.trends", "_points")(store.samples, metric)]
            first, last = (days[0], days[-1]) if days else (None, None)
        if first is not None:
            result["data_range"] = {"first_day": first, "last_day": last}
            if end is not None and end.isoformat() < last:
                if op == "compare":
                    result["window_note"] = (
                        f"This window ends on {end.isoformat()}; your data continues to {last}. "
                        + ("Leave out after_days to cover the data after the start (up to 365 days)." if explicit_after
                           else "A compare covers at most 365 days after the start by default; use op=series "
                                "for the later data."))
                else:
                    result["window_note"] = f"This series ends on {end.isoformat()}; your data continues to {last}."
        if note:
            result["rebuilding"] = note
        return result


def _oura_samples_ready(store, ctx, metric=None):
    with oura_ext.read_samples() as db:
        rollups = next(iter(oura_ext.read_rows(db, "SELECT 1 FROM sqlite_master WHERE name='daily_rollup'")), None)
        migrate = rollups and not oura_ext.copy_checked(db)
    if migrate:
        store.samples  # Run the 0.6.0 copy before the read-only snapshot.
    if metric and rollups:
        return _refresh_rollups(store, ctx)
    return None


def _signal_trend(ctx, args, policy):
    op = args["op"]
    compute = _need("health.signals", op)
    with _Store(include_vault=False) as store:
        _oura_samples_ready(store, ctx)
        now = datetime.now(timezone.utc)
        with oura_ext.read_samples() as db:
            if db is None and samples_path().is_file():
                return {"status": "unavailable", "reason": "data unavailable"}
            if op == "checkin":
                return compute(db, now, _cfg(ctx, "checkin_signal") is True)
            if op == "strain":
                return compute(db, now)
            if op == "sleep_timing":
                return _lane(compute, db, now, _int(args, "days", 28, 1, 90), args.get("free_days"))
            if op == "recovery":
                return compute(db, now, _int(args, "days", 28, 1, 90, clamp_high=True), _preference(ctx)[0])
            days = _int(args, "days", 30, 1, 90)
            path = vault_path()
            with oura_ext.read_samples(path) as vault:
                result, markdown = compute(db, vault, policy, now, days, journal_unavailable=vault is None and path.is_file())
        fd, filename = tempfile.mkstemp(dir=reports_dir(), prefix="breathing-review-", suffix=".part")
        part = Path(filename)
        path = part.with_suffix(".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(markdown)
            os.replace(part, path)
        finally:
            part.unlink(missing_ok=True)
        return {**result, **_file_url(path)}


def _oura_trend(store, ctx, policy, args):
    start = _date(args.get("from") or args.get("start"), "from")
    end = _date(args.get("to") or args.get("end"), "to")
    show_comments = args.get("show_comments") is True
    if args["op"] == "oura":
        collection = args.get("collection")
        if not collection:
            return {"collections": list(oura_views.COLLECTIONS)}
        if start and end and end < start:
            raise ToolError("Give an Oura date range from earliest to latest.")
        _oura_samples_ready(store, ctx)
        with oura_ext.read_samples() as db:
            return _lane(oura_views.records, db, collection, policy=policy, start=start, end=end,
                         show_comments=show_comments, limit=_int(args, "limit", 20, 1, 50),
                         offset=_int(args, "offset", 0, 0, 10_000_000))
    end = end or date.today()
    start = start or end - timedelta(days=30)
    if not 0 <= (end - start).days < 366:
        raise ToolError("Give an Oura tags date range of at most 366 days, from earliest to latest.")
    metric = str(args.get("metric") or "").strip()
    note = _oura_samples_ready(store, ctx, metric)
    with oura_ext.read_samples() as db:
        result = _lane(oura_views.tags, db, start, end, policy=policy, metric=metric,
                       tag=str(args.get("tag") or "").strip(), show_comments=show_comments)
    if note:
        result["rebuilding"] = note
    return result


def default_after_days(samples, metric: str, pivot: date, today: date | None = None) -> int:
    """The default after window, shared with the brief: from the start to the latest data on or before today, 28 to 365
    days, so a change that slows after the first weeks (a plateau) shows in its second half."""
    row = samples.execute("SELECT max(day) FROM daily_rollup WHERE metric=? AND day<=?",
                          (metric, (today or date.today()).isoformat())).fetchone()
    last = date.fromisoformat(row[0][:10]) if row and row[0] else pivot
    return min(365, max(28, (last - pivot).days + 1))


# Words that don't make a laboratory test another one: the usual specimen, and how a value is written.
_LAB_FILLER = frozenset("serum plasma blood ser plas bld whole in or of the total level test result by automated count".split())
_A1C_WORDS = frozenset("a1c hba1c hemoglobin haemoglobin glycated glycosylated".split())
# "[Mass/volume]" says how a value is written; "[Free]" or "[Mass Ratio]" would say what it is.
_LAB_PROPERTY = re.compile(r"\[[^]]*(?:/|\b(?:presence|fraction|entitic|time|titer|type|identifier|interpretation)\b)[^]]*\]")
_LAB_SPECIMENS = re.compile(r"\b(ser|serum|plas|plasma|bld|blood)/(?=(?:ser|serum|plas|plasma|bld|blood)\b)")


# How a laboratory writes a share: "%", "percent", "% of WBC", "/100 WBC", but not "CFU/100 mL".
_LAB_SHARE = re.compile(r"%|\bpct\b|\bper ?cent|(?:/|\bper)\s*100\b(?!\s*[mud\u00b5\u03bc]?l\b)", re.I)
_LAB_BLOOD = re.compile(r"\b(?:ser|serum|plas|plasma|bld|blood)\b")


def _lab_word(word: str) -> str:
    """One word of a laboratory name as it is compared: "Platelets" and "platelet" are one."""
    low = word.casefold()
    plural = len(low) > 4 and low.endswith("s") and not low.endswith(("ss", "us", "is", "as"))  # "DHEAS" isn't "DHEA"
    return word[:-1] if plural else word


def _lab_sides(name: str) -> list[set]:
    """The words on each side of a ratio ("/", ":" or "to"): LDL/HDL is not HDL/LDL. "Ratio" and "urine" describe the whole,
    wherever they stand. "Urine" doesn't if blood is named too, or if only it tells the sides apart (osmolality)."""
    sides = [{_lab_word(word) for word in re.findall(r"\w+", side)} - _LAB_FILLER for side in re.split(r"/|:|\bto\b", name)]
    for whole in ({"ratio"},) if _LAB_BLOOD.search(name) else ({"ratio", "urine"}, {"ratio"}):
        bare = [side - whole for side in sides]
        if len(sides) > 1 and all(bare) and all(side != bare[0] for side in bare[1:]):
            return bare
    return sides


def _lab_share(unit, name: str) -> bool:
    """Whether a result is a share of something. Nucleated red cells are counted per 100 white cells."""
    share = _LAB_SHARE.search(unit or "")
    return "fraction" in name or bool(share) and not ("100" in share[0] and re.search(r"\bnucleated\b|\bnrbc", name))


def _lab_matches(vault, lab: str, policy, start=None, end=None) -> tuple[list[dict], int]:
    """Visible tests whose recorded name holds every word of *lab*, closest first, and how many results are hidden.

    Rank 0 is the same test: the typed words, apart from filler on either side ("total creatinine" and "Creatinine
    [Mass/volume] in Serum"). A name with "/" or "%" is a ratio or a share, so it is the same only if both have the sign, "/" with the same sides.
    Rank 1 has words that start with the typed ones ("platelet" in "Platelets", but also "PT" in "PTH"), rank 2 parts of
    words ("LDL" in "VLDL"). A single letter must be a word of its own or have a number ("D" in "D3")."""
    visible, address = _need("health.fhir", "observation_visible"), _need("health.fhir", "observation_query")
    asked = " ".join(lab.casefold().split())
    typed = [_lab_word(word) for word in re.findall(r"\w+", lab)]
    typed = [word for word in typed if word.casefold() not in _LAB_FILLER] or typed
    a1c = {"a1c", "hba1c"} & {word.casefold() for word in typed} and {word.casefold() for word in typed} <= _A1C_WORDS
    typed = ["a1c"] if a1c else typed  # laboratories write "Hemoglobin A1c", "HbA1c" and more
    words = [word.casefold() for word in typed]
    if not words:
        return [], 0
    # LIKE ignores case for ASCII only, so any other letter is a wildcard here and compared below.
    like = ["%" + "".join(c if c.isascii() else "_" for c in word) + "%" for word in typed]
    found, withheld = {}, 0
    for row in vault.execute("SELECT * FROM observation WHERE " + " AND ".join(["name LIKE ?"] * len(like)) +
                             " ORDER BY effective_at,id", like):
        name = " ".join(row["name"].casefold().split())
        name_words = {_lab_word(word) for word in re.findall(r"\w+", name)}
        letters = {n.rstrip("0123456789") for n in name_words}  # "d" in "D3"
        if not all(word in name if len(word) > 1 else word in name_words | letters for word in words):
            continue
        if not visible(policy, row):
            day = str(row["effective_at"])[:10]
            withheld += (not start or day >= str(start)) and (not end or day <= str(end))
            continue
        bare = _LAB_SPECIMENS.sub(" ", _LAB_PROPERTY.sub(" ", name))
        plain = {_lab_word(word) for word in re.findall(r"\w+", bare)} - _LAB_FILLER
        same = name == asked or (plain <= _A1C_WORDS if a1c else
                                 plain == set(words) and ("%" in bare) == ("%" in asked)
                                 and _lab_sides(bare) == _lab_sides(_LAB_SPECIMENS.sub(" ", asked))
                                 and not (re.search(r"\bcounts?\b", asked) and _lab_share(row["unit"], name)))
        rank = 0 if same else 1 if a1c or all(any(n.startswith(w) for n in name_words) for w in words) else 2
        query = address(row["code_system"], row["code"], row["name"])
        test = found.setdefault((True, query) if row["code"] else (False, name), {"rank": rank})
        test.update(name=row["name"], query=query, rank=min(rank, test["rank"]), unit=row["unit"],
                    last=str(row["effective_at"] or "")[:10])
    return sorted(found.values(), key=lambda t: (t["rank"], t["name"], t["query"])), withheld


def lab_series(vault, lab: str, policy, *, start=None, end=None, include_other_units=False, by_word=True) -> dict:
    """A lab result over time, with points the policy hides removed and counted (shared with the brief).

    A code, a known short name or the recorded name of an uncoded test answers directly. Any other name is looked up
    among the recorded names (*by_word*): the one test with that name answers under its own name. Several, or tests that
    only hold the word, are listed without numbers."""
    extra = {"include_other_units": True} if include_other_units else {}

    def read(query, **window):
        return _lane(_need("health.fhir", "observation_series"), vault, query, policy=policy, **window, **extra)

    def listed(tests):
        names = Counter(test["name"].casefold() for test in tests)
        return [{key: test[key] for key in ("name", "query", *(("unit", "last") if names[test["name"].casefold()] > 1 else ()))}
                for test in tests]

    result = read(lab, start=start, end=end)
    known = read(lab) if start or end else result  # an empty date range must not turn into another test
    own = [*(known.get("points") or []), *(known.get("unplotted_points") or [])]
    on_file = bool(own or known.get("withheld"))
    if by_word and not _LOINC.match(lab) and "|" not in lab:
        tests, hidden = _lab_matches(vault, lab, policy, start, end)
        on_file = bool(on_file or tests or hidden)
        if own or known.get("withheld"):
            others = [t for t in tests if t["query"] not in {p["code"] for p in own} and t["rank"] < 2
                      and t["query"].casefold() != lab.casefold()]
            newest = max((p["date"] for p in own), default="")[:10]
            if newer := [t for t in others if t["name"].casefold() == lab.casefold() and t["last"] > newest]:
                result["note"] = (f"A test with the same name but its own code has newer results, up to {newer[0]['last']}, in "
                                  f"{newer[0]['unit'] or 'no unit'}. It can be from another specimen or method: ask again with "
                                  f"the query {newer[0]['query']}, and say which one you quote.")
        else:
            closest = [t for t in tests if t["rank"] == 0]
            if len(closest) != 1 and tests:
                return {"name": lab, "points": [], "matches": listed(closest or tests), **_withheld(hidden),
                        "note": "Several tests match this name. Ask again with the query of the one you mean." if closest else
                                "No test on file has exactly this name. These hold the word but can be other tests: "
                                "ask again with the query only if one is what you mean."}
            others = [t for t in tests if t not in closest]
            if closest:
                result = read(closest[0]["query"], start=start, end=end)
                result["name"] = closest[0]["name"]
                if result["name"].casefold() != lab.casefold():
                    result["asked"] = lab
            result["withheld"] = max(hidden, int(result.get("withheld") or 0))
        if others:
            result["other_tests"] = listed(others)
    withheld = int(result.pop("withheld", 0) or 0)
    points = list(result.get("points") or [])
    if withheld and not points and not result.get("unplotted_points"):
        kept = {key: result[key] for key in ("asked", "other_tests") if key in result}
        return {"name": result.get("name", lab), "points": [], **kept, **_withheld(withheld)}  # no dates, units or coverage
    units = sorted({p["unit"] for p in points if p.get("unit")})
    out = {**result, "points": points, "unit": units[0] if len(units) == 1 else units}
    if not points and not withheld:
        none = ("No results for this lab in these dates." if (start or end) and on_file else
                "No results for this lab: no visible test on file has this name. op=metrics lists the names on file."
                if vault.execute("SELECT 1 FROM observation LIMIT 1").fetchone() else
                "No results for this lab. Import records (FHIR JSON or an Apple Health export with Health Records).")
        withdrawn = None if on_file else _need("health.fhir", "left_out")(vault, policy, "Observation")
        out["note"] = " ".join(filter(None, (none, withdrawn, out.get("note"))))
    return {**out, **_withheld(withheld)}


# ---------------------------------------------------------------- caduceus_capture: import

_IMPORTERS = {
    SourceKind.DTC.value: ("genome.dtc", "import_dtc", "vault"),
    SourceKind.PROMETHEASE.value: ("genome.promethease", "import_promethease", "vault"),
    SourceKind.APPLE_HEALTH.value: ("health.apple", "import_apple_health", "both"),
    SourceKind.HAE.value: ("health.hae", "import_hae", "both"),
    SourceKind.FHIR.value: ("health.fhir", "import_fhir", "vault"),
}


def _import(args: dict, *, ctx=None) -> dict:
    try:
        path = check_user_path(args.get("path"))
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    kind = sources.sniff_kind(path)
    if kind not in _IMPORTERS:
        raise ToolError("not a recognised file: expected 23andMe, AncestryDNA, MyHeritage, FamilyTreeDNA or Living DNA raw data, "
                        "a Promethease report, "
                        "an Apple Health export.zip, Health Auto Export JSON or FHIR JSON. Whole-genome VCF files are not supported yet.")
    module, name, dbs = _IMPORTERS[kind]
    importer = _need(module, name)
    preference = _preference(ctx)[0] if dbs == "both" else None

    def run():
        vault = open_vault()
        try:
            if dbs == "both":
                samples = open_samples()
                try:
                    return importer(samples, vault, src, preference=preference).as_dict()
                finally:
                    samples.close()
            return importer(vault, src).as_dict()
        finally:
            vault.close()

    with jobs.preparing():  # /caduceus erase refuses until the copy is made and its job has started
        with _Store() as store:
            src, existed = sources.store_source(store.vault, path, kind)
        outcome = jobs.submit(src.sha256, run, wait_s=IMPORT_WAIT_S)
    base = {"file": src.original_name, "kind": kind, "source_id": src.id, "already_in_vault": existed}
    if outcome["state"] == "done":
        return {**base, **outcome["result"]}
    if outcome["state"] == "error":
        raise ToolError(f"import failed: {outcome['error']}")
    with _Store() as store:
        run_id = sources.running_run_for(store.vault, src.id)
    note = ("Already importing this file." if outcome["state"] == "busy" else
            "The import continues in the background; check it with caduceus_capture op=status.")
    return {**base, "status": "running", "import_run_id": run_id, "note": note}


_CLINICAL_REPLAY_PROGRESS = {"sources_done": 0, "sources_total": 0}
# The result of a replay that finished after its call had already answered "running", per plugin data folder.
# The next op=replay returns it once, so a slow replay's counts or blocked reasons are never lost.
_CLINICAL_REPLAY_FINISHED: dict = {}


def _replay() -> dict:
    from .health import replay

    key = str(data_dir())

    def running():
        return {"status": "running", "sources_read": _CLINICAL_REPLAY_PROGRESS["sources_done"],
                "added": {"condition": 0, "observation": 0, "report": 0},
                "progress": dict(_CLINICAL_REPLAY_PROGRESS)}

    def progress(value):
        global _CLINICAL_REPLAY_PROGRESS
        _CLINICAL_REPLAY_PROGRESS = dict(value)

    def run():
        progress({"sources_done": 0, "sources_total": 0})
        with closing(open_vault()) as vault:
            result = replay.replay(vault, progress=progress)
        _CLINICAL_REPLAY_FINISHED[key] = result
        return result

    with jobs.preparing():
        if jobs.is_active("clinical-replay"):
            return running()
        if key in _CLINICAL_REPLAY_FINISHED:
            return {**_CLINICAL_REPLAY_FINISHED.pop(key), "finished_in_background": True}
        if jobs.any_active():
            # A replay may have won admission since the first check.
            if jobs.is_active("clinical-replay"):
                return running()
            return {"status": "blocked", "reason": "an import job is running", "sources_read": 0,
                    "added": {"condition": 0, "observation": 0, "report": 0}}
        outcome = jobs.submit("clinical-replay", run, wait_s=IMPORT_WAIT_S)
    if outcome["state"] == "done":
        _CLINICAL_REPLAY_FINISHED.pop(key, None)
        return outcome["result"]
    if outcome["state"] == "error":
        raise ToolError("Clinical replay failed")
    return running()


def _backfill_days(ctx, source) -> int:
    key = f"{source}_backfill_days"
    value = _cfg(ctx, key)
    return value if type(value) is int and 1 <= value <= 3650 else _CONFIG_DEFAULTS[key]


def _hae_backfill_days(ctx) -> int:
    return _backfill_days(ctx, "hae")


def _hae_server(ctx) -> str:
    server = _cfg(ctx, "hae_mcp_server")
    return server if isinstance(server, str) and server.strip() else _CONFIG_DEFAULTS["hae_mcp_server"]


def _sync_job(parser, prepare_source, sync, label):
    def run():
        with closing(open_vault()) as vault, closing(open_samples()) as samples:
            return sync(samples, vault).as_dict()

    with jobs.preparing():
        with _Store() as store:
            src, key = prepare_source(store.vault)
            previous = store.vault.execute(
                "SELECT id,status,errors_json,progress_json FROM import_run WHERE source_id=? AND parser=? "
                "AND status<>'running' ORDER BY id DESC LIMIT 1", (src.id, parser)).fetchone()
            base = {"file": src.original_name, "kind": src.kind, "source_id": src.id}
            if (previous is not None and previous["status"] in ("failed", "interrupted") and
                    not json.loads(previous["progress_json"] or "{}").get("reported")):
                errors = json.loads(previous["errors_json"] or "[]")
                base["previous_sync"] = {"import_run_id": previous["id"], "status": previous["status"],
                                         "error": errors[-1] if errors else None}
        job_key = parser.replace("_", "-")
        if key is not None:
            job_key += ":" + key
        outcome = jobs.submit(job_key, run, wait_s=IMPORT_WAIT_S)
    if outcome["state"] == "done":
        with _Store() as store, write_txn(store.vault):
            store.vault.execute(
                "UPDATE import_run SET progress_json=json_set(COALESCE(progress_json,'{}'),'$.reported',1) WHERE id=?",
                (outcome["result"]["run_id"],))
        return {**base, **outcome["result"]}
    if outcome["state"] == "error":
        raise ToolError(f"{label} sync failed")
    with _Store() as store:
        run_id = sources.running_run_for(store.vault, src.id)
    return {**base, "status": "busy" if outcome["state"] == "busy" else "running", "import_run_id": run_id}


def _sync_hae(ctx, preference, _session_id):
    call_mcp = getattr(ctx, "call_mcp", None)
    if not callable(call_mcp):
        raise ToolError("This Hermes cannot give plugins MCP access; Health Auto Export sync needs Hermes 0.23.0 or newer.")
    server = _hae_server(ctx)
    backfill = _hae_backfill_days(ctx)
    sync = _need("health.hae", "sync_hae")

    def prepare(vault):
        return sources.virtual_source(vault, "hae_sync", server, f"Health Auto Export (MCP server {server})"), server

    def run(samples, vault):
        return sync(lambda tool, args: call_mcp(server, tool, args, timeout=120), samples, vault,
                    server=server, backfill_days=backfill, today=date.today(), preference=preference)

    return _sync_job("hae_sync", prepare, run, "Health Auto Export")


_OVERVIEW_UNSET = object()


def _sync_conduit(ctx, preference, session_id, overview=_OVERVIEW_UNSET):
    from .health import conduit

    if not conduit.conduit_available(ctx):
        raise ToolError(conduit.MISSING)
    backfill = _backfill_days(ctx, "conduit")
    today = date.today()
    if overview is _OVERVIEW_UNSET:
        overview = conduit.dispatch_conduit({"action": "overview"}, session_id=session_id, ctx=ctx)
    devices = conduit.devices_for(overview)

    def call(args):
        if args["action"] == "overview":
            return overview
        return conduit.dispatch_conduit(args, session_id=session_id, ctx=ctx)

    def sync_device(device_id, label):
        def run(samples, vault):
            return conduit.sync_conduit(call, samples, vault, backfill_days=backfill, today=today,
                                        preference=preference, device_id=device_id)

        return _sync_job(conduit.PARSER, lambda vault: conduit.source_for(vault, device_id, label), run, "Conduit")

    if not devices:
        # Explicit Conduit still records the tool's error without a device-specific watermark.
        return {"conduit": sync_device("", "Conduit")}
    results = {}
    for device, label in devices:
        key = "conduit" if len(devices) == 1 else "conduit" + label.removeprefix("Conduit")
        try:
            results[key] = sync_device(device["id"], label)
        except ToolError as exc:
            if len(devices) == 1:
                raise
            results[key] = {"status": "failed", "error": str(exc)}
    return results


_OURA_ACCOUNT_PROBLEMS = {
    "mismatch": "This is a different Oura account from the one stored here. Nothing was changed. Run /caduceus oura "
                "connect and approve the first account again. To switch accounts for good, /caduceus erase removes the "
                "stored Oura data, together with everything else Caduceus stored on this machine.",
    "unverified": "Oura did not answer, so the connected account could not be checked against the one stored here. "
                  "Nothing was changed. Try again later.",
}


def _sync_oura(ctx, preference, _session_id):
    from .health import oura

    status = oura_auth.status()
    if not status["connected"]:
        raise ToolError(oura_auth.CONNECT_FIRST)
    if status["needs_reconnect"]:
        raise ToolError(oura_auth.RECONNECT)
    backfill = _backfill_days(ctx, "oura")

    def run(samples, vault):
        problem = oura_ext.check_account(oura_ext.stored_account(samples), lambda **kw: oura_auth.access_token(ctx, **kw))
        if problem:
            problem = _OURA_ACCOUNT_PROBLEMS.get(problem, problem)
            failed = sources.begin_run(vault, oura.source_for(vault), oura.PARSER, oura.PARSER_VERSION)
            sources.finish_import(vault, failed.id, counts={}, status="failed", errors=[problem])
            return ImportResult("failed", failed.id, failed.source_id, warnings=[problem])
        client = oura.OuraClient(lambda **kw: oura_auth.access_token(ctx, **kw))
        today, early, read = date.today(), set(), client.list

        def listed(collection, *dates):
            docs = read(collection, *dates)
            early.update((collection, str(doc.get("id"))) for doc in docs
                         if isinstance(doc, dict) and (oura._day(doc) or today) > today)
            return docs

        client.list = listed  # the core sync leaves out records dated after today without counting them
        result = oura.sync_oura(client, samples, vault, backfill_days=backfill, today=date.today(),
                              preference=preference, scopes=status["scopes"], reread_days=14)
        oura_ext.record_early(samples, today, len(early))
        if early:
            result.warnings.append(f"Oura records dated after today by this computer's date ({today}): {len(early)}. "
                                   "They are not stored yet. Sync again once that day starts here.")
        oura_ext.start_extension(result.status, status["scopes"], backfill, date.today())
        return result

    return _sync_job(oura.PARSER, lambda vault: (oura.source_for(vault), None), run, "Oura")


def _sync_sources(ctx) -> list:
    configured = _cfg(ctx, "sync_sources")
    return configured if isinstance(configured, list) else _CONFIG_DEFAULTS["sync_sources"]


def _sync_eva01(ctx, preference, session_id):
    from .health import eva01

    if not eva01.eva01_available(ctx):
        raise ToolError(eva01.MISSING)
    backfill = _backfill_days(ctx, "eva01")
    overview = eva01.dispatch_eva01({"kind": "overview"}, session_id=session_id, ctx=ctx)
    devices = eva01.devices_for(overview)

    def sync_device(device_id, label):
        def call(args):
            if args == {"kind": "overview"}:
                return overview
            return eva01.dispatch_eva01(args, session_id=session_id, ctx=ctx)

        def run(samples, vault):
            today = date.today()
            return eva01.sync_eva01(call, samples, vault, backfill_days=backfill, today=today,
                                    preference=preference, device_id=device_id or None)

        return _sync_job(eva01.PARSER, lambda vault: eva01.source_for(vault, device_id, label), run, "EVA01")

    if not devices:
        return {"eva01": sync_device("", "EVA01")}
    out = {}
    for device, label in devices:
        key = "eva01" if len(devices) == 1 else "eva01" + label.removeprefix("EVA01")
        try:
            out[key] = sync_device(device["id"], label)
        except ToolError as exc:
            if len(devices) == 1:
                raise
            out[key] = {"status": "failed", "error": str(exc)}
    return out


def _phone_apps(ctx):
    from .registration import parse_phone_apps

    return parse_phone_apps(_cfg(ctx, "phone_apps"))


def _sync_status(results):
    priority = {"failed": 2, "running": 1, "busy": 1, "succeeded": 0}
    states = (r["status"] if r["status"] in priority else "failed" for r in results.values())
    return max(states, key=priority.get, default="succeeded")


def _sync_phone_app(ctx, state, spec, backfill, preference, session_id):
    from .health import phoneapp
    from .registration import phone_plugin_loaded

    def dispatch(args):
        if not state.active or not phone_plugin_loaded(ctx, spec.plugin):
            return {"ok": False, "error": "temporarily_unavailable"}
        try:
            reply = ctx.dispatch_tool(spec.tool, args, session_id=session_id)
            return json.loads(reply) if isinstance(reply, str) else reply
        except Exception:
            return {"ok": False, "error": "temporarily_unavailable"}

    overview = dispatch({"kind": "overview"})

    def call(args):
        return overview if args["kind"] == "overview" else dispatch(args)

    def sync_device(device_id, label):
        def run(samples, vault):
            return phoneapp.sync(spec, call, samples, vault, backfill_days=backfill, today=date.today(),
                                 preference=preference, device_id=device_id or None)

        try:
            return _sync_job(spec.parser, lambda vault: phoneapp.source_for(spec, vault, device_id, label), run, label)
        except ToolError as exc:
            return {"status": "failed", "error": str(exc)}
        except Exception:
            return {"status": "failed", "error": "The phone app's sync could not start. Try again on the next sync."}

    devices = [(device["id"], label) for device, label in phoneapp.devices_for(spec, overview)]
    results = {device_id: sync_device(device_id, label) for device_id, label in devices or [("", spec.label)]}
    return {"status": _sync_status(results), "sources": results}


def _sync_phone(ctx, preference, session_id):
    from .health import phoneapp
    from .registration import phone_declarations, phone_plugin_loaded

    apps = _phone_apps(ctx)
    if not apps:
        return {"status": "succeeded", "sources": {}}
    state = phone_declarations(ctx)
    declared = state.ask(ctx, apps)
    backfill = _backfill_days(ctx, "phone")
    results = {}
    for plugin, tool, label in apps:
        if not phone_plugin_loaded(ctx, plugin):
            error = "This phone app is not loaded in this Hermes profile."
        elif not tool.endswith("_health"):
            error = "The listed phone app tool must end in _health."
        elif (plugin, tool) not in declared:
            error = "The listed phone app tool did not declare caduceus-phone/1 for this sync. Try again on the next sync."
        else:
            results[label] = _sync_phone_app(ctx, state, phoneapp.phone_spec(plugin, tool, label),
                                             backfill, preference, session_id)
            continue
        results[label] = {"status": "failed", "error": error, "sources": {}}
    return {"status": _sync_status(results), "sources": results}


def _sync(ctx, args, session_id=None) -> dict:
    from .health import conduit

    syncers = {"hae": _sync_hae, "conduit": _sync_conduit, "eva01": _sync_eva01, "phone": _sync_phone, "oura": _sync_oura}
    source = args.get("source", "all")
    explicit = source != "all"
    if explicit and source not in tuple(syncers):
        raise ToolError("source must be one of hae, conduit, eva01, phone, oura or all")
    preference, warnings = _preference(ctx)
    names = []
    overview = _OVERVIEW_UNSET
    for name in ([source] if explicit else _sync_sources(ctx)):
        candidates = [name]
        if name == "auto":
            if overview is _OVERVIEW_UNSET:
                overview = (conduit.dispatch_conduit({"action": "overview"}, session_id=session_id)
                            if conduit.conduit_available() else None)
            candidates = ["conduit" if conduit.devices_for(overview) else "hae"]
            if oura_auth.status()["connected"]:
                candidates.append("oura")
        for candidate in candidates:
            if candidate not in tuple(syncers):
                warnings.append("Unknown health source in sync_sources: unknown")
            elif candidate not in names:
                names.append(candidate)
    if not names:
        return {"status": "failed", "error": "No health source to sync. Check sync_sources in the Caduceus config.",
                "warnings": warnings}
    results = {}
    for name in names:
        try:
            if name == "conduit":
                results.update(_sync_conduit(ctx, preference, session_id, overview))
            elif name == "eva01":
                results.update(_sync_eva01(ctx, preference, session_id))
            else:
                results[name] = syncers[name](ctx, preference, session_id)
        except ToolError as exc:
            if explicit:
                raise
            results[name] = {"status": "failed", "error": str(exc)}
    if len(results) == 1:
        result = next(iter(results.values()))
    else:
        result = {"status": _sync_status(results), "sources": results}
        previous = next((r["previous_sync"] for r in results.values() if "previous_sync" in r), None)
        if previous is not None:
            result["previous_sync"] = previous
    if warnings:
        result.setdefault("warnings", []).extend(warnings)
    return result


# ---------------------------------------------------------------- caduceus_capture: records

_EVENT_WORDS = {"start": "Started", "dose_change": "Changed the dose of", "stop": "Stopped"}


def _medication(ctx, args: dict) -> dict:
    drug_in = str(args.get("drug") or "").strip()
    if not drug_in:
        raise ToolError("give the drug name")
    event = args.get("event") or "start"
    if event not in _EVENT_WORDS:
        raise ToolError("event must be start, dose_change or stop")
    when = _date(args.get("date"), "date")
    if when is None:
        raise ToolError("give the date (ISO, e.g. 2026-05-01)")
    try:
        generic = _need("knowledge.pack", "normalize_drug")(drug_in) or drug_in.lower()
    except ToolError:
        generic = drug_in.lower()
    brand = args.get("brand") or (drug_in if generic != drug_in.lower() else None)
    dose = str(args["dose"]).strip() if args.get("dose") not in (None, "") else None
    preview = {"drug": generic, "brand": brand, "event": event, "dose": dose, "date": when.isoformat()}
    if args.get("confirm") is not True:
        return {"needs_confirmation": True, "preview": preview,
                "instruction": "Show these details to the user. Call again with confirm=true only after they agree."}
    category = medication_category("\n".join(str(x) for x in (generic, brand, drug_in) if x))
    now = sources.now_iso()
    with _Store() as store, write_txn(store.vault):
        vault = store.vault
        row = vault.execute("SELECT id, brand, dose, category FROM medication_event WHERE drug=? AND event=? "
                            "AND occurred_on=? AND source='user'", (generic, event, when.isoformat())).fetchone()
        outcome, previous_dose, conflict, replaced = "recorded", None, False, {}
        if row is None:
            cur = vault.execute(
                "INSERT INTO medication_event(drug, brand, event, dose, occurred_on, source, note, category, created_at) "
                "VALUES (?,?,?,?,?,'user',?,?,?)",
                (generic, brand, event, dose, when.isoformat(), args.get("text"), category.value, now))
            ref = cur.lastrowid
        else:
            ref, outcome = row["id"], "already_recorded"
            if row["category"] in {c.value for c in SENSITIVE}:
                # A sensitive record keeps its category, and details that point at another one never join it.
                conflict = category in SENSITIVE and category.value != row["category"]
                category = Category(row["category"])
            changed = {} if conflict else {k: v for k, v in (("dose", dose), ("brand", brand)) if v and v != row[k]}
            if changed:  # the user confirmed new details for the same event: the record follows them
                previous_dose, outcome = row["dose"], "updated"
                replaced = {"replaced": {"dose": row["dose"], "brand": row["brand"]}}
                vault.execute("UPDATE medication_event SET " + ", ".join(f"{k}=?" for k in changed) + " WHERE id=?",
                              (*changed.values(), ref))
            if category.value != row["category"]:
                vault.execute("UPDATE medication_event SET category=? WHERE id=?", (category.value, ref))
        stored = vault.execute("SELECT * FROM medication_event WHERE id=?", (ref,)).fetchone()
        words = _EVENT_WORDS[event]
        search_index.index_doc(
            vault, kind="medication", ref=f"user:{ref}",
            title=f"{words} {generic}" + (f" ({stored['brand']})" if stored["brand"] else ""),
            body=f"{words} {generic} on {when.isoformat()}. Dose: {stored['dose'] or 'not given'}.",
            category=category, ts=when.isoformat())
        stored_text = search_index.medication_text(vault, stored)
        if outcome != "already_recorded":
            vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                          (now, "agent", f"medication_{outcome}", json.dumps({**preview, **replaced})))
    if not medication_visible(policy_for(ctx), category):
        return {"saved": True,
                "note": (f"Recorded. Your privacy settings hide {category.value} items, so this medication and "
                         "anything already stored about it stay out of searches, the brief and this reply until the "
                         "user unlocks it with /caduceus.")}
    if not medication_visible(policy_for(ctx), category, text=f"{stored_text}\n{previous_dose or ''}"):
        return {"saved": True, "note": "Recorded. Your privacy settings hide this medication; only the user can "
                "change visibility with /caduceus."}
    out = {"recorded": outcome == "recorded", "already_recorded": outcome == "already_recorded",
           "updated": outcome == "updated", **preview, "brand": stored["brand"], "dose": stored["dose"]}
    if previous_dose is not None:
        out["previous_dose"] = previous_dose
    return out


def _journal(ctx, args: dict) -> dict:
    text = str(args.get("text") or "").strip()
    if not text:
        raise ToolError("give the note text")
    when = _date(args.get("date"), "date") or date.today()
    category = categorize(text=text, default=Category.WELLNESS)
    now = sources.now_iso()
    with _Store() as store, write_txn(store.vault):
        cur = store.vault.execute("INSERT INTO journal(ts, text, category, created_at) VALUES (?,?,?,?)",
                                  (when.isoformat(), text, category.value, now))
        search_index.index_doc(store.vault, kind="journal", ref=str(cur.lastrowid), title=f"Note {when.isoformat()}",
                               body=text, category=category, ts=when.isoformat())
    policy = policy_for(ctx)
    if not (visible(policy, category, kind="journal")
            and text_visible(policy, text)):
        return {"saved": True, "note": "Recorded. Your privacy settings hide this note; only the user can change "
                "visibility with /caduceus."}
    reply = {"saved": True, "date": when.isoformat(), "category": category.value}
    if _need("brief", "ALLERGY_WORD").search(text):
        reply["note"] = ("This note mentions an allergy or intolerance. If it is the user's own, offer to record it with "
                         "op=allergy too: notes are not read into the allergy list.")
    return reply


def _words(args: dict, key: str, limit: int) -> str | None:
    value = args.get(key)
    if value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise ToolError(f"{key} must be text of at most {limit:,} characters")
    return value.strip() or None


def _choice(args: dict, key: str, choices) -> str | None:
    value = args.get(key)
    if value in (None, ""):
        return None
    if value not in choices:
        raise ToolError(f"{key} must be one of: " + ", ".join(choices))
    return value


def _history_entry(kind, name, occurred, details) -> dict:
    return {"kind": kind, "name": name, "date": occurred, **details}


def _history(ctx, kind: str, args: dict) -> dict:
    """The user's own allergies and operations: add or correct (ref), once confirmed. Only the user can remove one, with
    /caduceus remove: a tool can't tell whether a confirmation really came from them."""
    from .health import fhir, history

    policy = policy_for(ctx)
    removing = args.get("remove") is True
    name, when = _words(args, "name", 200), _words(args, "date", 40)
    details = {"note": _words(args, "text", 2000)}
    if kind == "allergy":
        allergen = _choice(args, "allergen", ("food", "medication", "environment"))
        details.update(type=_choice(args, "allergy_type", ("allergy", "intolerance")),
                       allergens=[allergen] if allergen else None, reaction=_words(args, "reaction", 200))
    else:
        details["body_site"] = _words(args, "body_site", 200)
    details = {k: v for k, v in details.items() if v}
    if when is not None:
        when = fhir._date_value(when)[0]
        if when is None or len(when) > 10:
            raise ToolError("date must be a year, a month or a day (2019, 2019-05 or 2019-05-03); add approximate=true "
                            "when the user is not sure, or leave it out when they don't know")
        if when > date.today().isoformat()[:len(when)]:
            raise ToolError("that date is in the future: this records what already happened (op=journal keeps plans)")
        details["approximate"] = args.get("approximate") is True  # a new date replaces the old one's precision
    elif args.get("approximate") is True:
        details["approximate"] = True
    with _Store() as store, write_txn(store.vault):
        vault, row = store.vault, None
        if args.get("ref"):
            asked, _, key = str(args["ref"]).partition(":")
            row = vault.execute("SELECT * FROM health_history WHERE id=? AND kind=?", (key, asked)).fetchone()
            if row is None or asked != kind:
                raise ToolError(f"no {kind} entry with that ref")
            if not history.shown(policy, row):
                return {"withheld": True, "reason": "hidden by your privacy settings"}
            if row["source"] != "user":
                raise ToolError("that entry came from imported records; only entries the user added can be corrected here")
        elif removing or args.get("undo") is True:
            raise ToolError("give the ref of the entry, from caduceus_search")
        elif not name:
            raise ToolError("give the name of the " + ("substance" if kind == "allergy" else "operation or procedure"))
        stored = None
        if row is None:
            row = history.user_row(vault, kind, name, when, details)
            if row is not None and args.get("confirm") is not True and not history.shown(policy, row):
                row = None  # a hidden entry takes the new details on saving, and is never mentioned before that
            elif row is not None:
                name = row["name"]
        if row is not None:
            stored = history.entry_of(row)
            name, when = name or row["name"], when or row["occurred"]
            details = {**stored["details"], **details}
            stored = _history_entry(kind, row["name"], row["occurred"], stored["details"])
            if args.get("undo") is True and not removing:  # exactly as it was, also without what the correction added
                if not (before := history.earlier(row)):
                    raise ToolError("there is nothing to undo: no earlier version of this entry is stored")
                name, when, details = before[-1]["name"], before[-1]["occurred"], before[-1]["details"]
        if removing:
            return {"removed": False, "action": "remove", "preview": stored, "user_command": f"/caduceus remove {kind}:{row['id']}",
                    "instruction": "Nothing was removed, and you can't remove it. Show the entry to the user. If they want it gone, "
                                   "they type the user_command in this chat themselves."}
        details = {k: v for k, v in details.items() if v and k != "none_known"}  # read again from the name on saving
        if args.get("confirm") is not True:
            action = "correct" if row is not None else "add"
            return {"needs_confirmation": True, "action": action,
                    "preview": _history_entry(kind, name, when, details),
                    **({"stored": stored} if action == "correct" else {}),
                    "instruction": "Show these details to the user. Call again with confirm=true only after they agree."}
        try:
            saved, outcome = history.save_user(vault, {"kind": kind, "name": name, "occurred": when,
                                                       "details": details}, row)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        ref = f"{kind}:{saved['id']}"
        if outcome != "already_recorded":
            vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                          (sources.now_iso(), "agent", f"{kind}_{outcome}", json.dumps({"ref": ref})))
        if not history.shown(policy, saved):
            return {"saved": True, "note": "Recorded. Your privacy settings hide this entry; only the user can change "
                    "visibility with /caduceus."}
        entry = history.entry_of(saved)
    return {"recorded": outcome == "recorded", "already_recorded": outcome == "already_recorded",
            "updated": outcome == "updated", "ref": ref, **({"previous": stored} if outcome == "updated" else {}),
            **_history_entry(kind, entry["name"], entry["occurred"], entry["details"])}


_REPORT_LOCK = threading.Lock()  # two chats at the same report in this process: one replaces its folder while the other writes into it


def _lab_report(ctx, args: dict) -> dict:
    """Read a laboratory report, show what was read, and save only what the user confirmed. Off unless switched on."""
    from .health import labreport

    try:
        with _REPORT_LOCK, jobs.preparing():  # /caduceus erase refuses while the Mac reads
            return _lab_report_steps(ctx, args, labreport)
    except labreport.ReportError as exc:
        raise ToolError(str(exc)) from exc


def _lab_report_steps(ctx, args, labreport):
    mode, policy = _cfg(ctx, "lab_reports"), policy_for(ctx)
    ref = str(args.get("ref") or "").removeprefix("lab_report:")
    if ref and args.get("remove") is True:  # also when the setting is off again
        draft = labreport.load(ref)
        with _Store() as store:
            return {"removed": False, "action": "remove", "file": draft["file"] if text_visible(policy, draft["file"]) else "(hidden)",
                    "saved_results": labreport.saved_count(store.vault, ref), "user_command": f"/caduceus remove lab_report:{ref}",
                    "instruction": "Nothing was removed, and you can't remove it. Tell the user what would go: every result saved from this "
                                   "report, the kept copy and the check page. If they want that, they type the user_command in this chat "
                                   "themselves."}
    if mode not in ("mac", "both"):
        raise ToolError("Reading lab reports is off. The user can switch it on with the plugin setting lab_reports: "
                        "'both' (recommended: the agent's model reads scans and photos too, so its provider sees the "
                        "page) or 'mac' (only this Mac sees the picture, and the agent gets the lines that were read)."
                        + ("" if labreport.mac_available() else " This computer is not a Mac: 'mac' does not work here, and "
                           "with 'both' only the agent's model reads, photos but no PDFs, and the user checks every line."))
    if not allowed(policy, Category.RECORDS):
        raise ToolError("Medical records are hidden by the user's privacy settings, so a report can't be shown for checking.")
    day, fixes, checked = _report_day(args.get("date")), args.get("fixes") or [], args.get("checked") or []
    skip = args.get("skip") or []
    if not (isinstance(fixes, list) and all(isinstance(f, dict) and type(f.get("line")) is int for f in fixes)):
        raise ToolError("fixes must be a list such as [{\"line\": 3, \"value\": \"4.1\"}]")
    if not all(isinstance(numbers, list) and all(type(n) is int for n in numbers) for numbers in (checked, skip)):
        raise ToolError("checked and skip must be lists of line numbers")
    if len({f["line"] for f in fixes}) < len(fixes):
        raise ToolError("fixes names a line twice: put everything the user corrected in it into one entry")
    confirming, need_rows, again = args.get("confirm") is True, False, False
    if ref:
        draft = labreport.load(ref)
    elif confirming or fixes or checked or skip or args.get("decimal_sign"):
        raise ToolError("the user has to see the lines first: read the report with path alone, then call again with its ref")
    else:
        try:
            path = check_user_path(args.get("path"))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        rows = args.get("rows")
        if rows is not None and (not isinstance(rows, list) or len(rows) > labreport.MAX_LINES):
            raise ToolError(f"rows must be a list of at most {labreport.MAX_LINES} lines")
        ref = labreport.ref_of(path)
        with _Store() as store:
            on_file = labreport.saved_count(store.vault, ref)
        draft = labreport.load(ref) if labreport.has_draft(ref) else None
        # Once the lines were shown, a new reading by the agent is no longer independent, and corrections would be lost.
        again = draft is not None and (on_file or any(line.get("listed") for line in draft["lines"]))
        if not again:
            if mode == "mac" and not labreport.mac_available():
                raise ToolError("lab_reports is set to 'mac', which needs a Mac, so this report can't be read here. Never read it "
                                "yourself: the user chose that no model sees the page.")
            draft = labreport.read(path, rows if mode == "both" else None)
            need_rows = mode == "both" and rows is None and any(how == "picture" for _, how in draft["pages"])
    ref = draft["ref"]
    if day and day != draft["date"]:
        draft.update(date=day, saved=[])  # the results on file keep the old day until the user confirms again
    fixes = {f["line"]: f for f in fixes}
    if (sign := args.get("decimal_sign")) not in (None, "", ".", ","):
        raise ToolError("decimal_sign must be . or ,")
    sign = draft["decimal_sign"] = sign or draft.get("decimal_sign")  # one answer for the whole report; a second one replaces it
    listed = {line["line"] for line in draft["lines"] if labreport.shown(policy, draft, line)}
    if unknown := (set(fixes) | set(checked) | set(skip)) - listed:  # a hidden line is not there
        raise ToolError(f"no line {min(unknown)} in this report")
    parts = ("name", "value", "unit", "range", "flag")
    flags_used = any(line.get("flag") for line in draft["lines"])
    with _Store() as store:
        for line in draft["lines"]:
            if line["line"] in fixes:
                labreport.set_decimal(line, None, flags_used)  # a correction is written as the report prints it
            if fix := fixes.get(line["line"]):
                new = labreport.clean_row({**{k: line.get(k) for k in parts}, **fix})
                labreport.correct(line, new, flags_used)
                line["printed"] = [line["value"], line["range"]]
                draft["saved"] = [n for n in draft["saved"] if n != line["line"]]
            shown = line["value"], line["range"]
            if sign:
                labreport.set_decimal(line, sign, flags_used)
            if (line["value"], line["range"]) != shown:
                draft["saved"] = [n for n in draft["saved"] if n != line["line"]]
            if line["line"] in skip:
                line.update(skipped=True, approved=False)
                draft["saved"] = [n for n in draft["saved"] if n != line["line"]]
            elif line["line"] in checked or line["line"] in fixes:
                line["skipped"] = False
            line["hidden"] = not labreport.shown(policy, draft, line)
            line["known"] = labreport.known(store.vault, draft, line)
        for row in draft["unread"]:
            row["hidden"] = not text_visible(policy, row["text"])
        draft["file_hidden"] = not text_visible(policy, draft["file"])
        draft["private_pages"] = labreport.private_pages(policy, draft)
        labreport.store(draft)
        if need_rows:
            place = labreport.folder(ref)
            return {"needs_rows": True, "pictures": [{"page": n, "path": str(place / f"page-{n}.png")}
                                                     for n, how in draft["pages"] if how == "picture"],
                    **({"hidden_subjects": "The pictures show the whole page, also subjects the user has hidden. Tell the user before you look, and "
                                           "don't mention what you see of them."} if policy.describe()["hidden_categories"] or policy.level != "open" else {}),
                    "instruction": "These pages are pictures. Look at them yourself first (vision_analyze reads such a path) and copy "
                                   "every result exactly as printed, then call again with the same report path and rows. Your reading "
                                   "must not depend on the Mac's, so that is shown afterwards. If a heading above a result names urine or "
                                   "another specimen, add it as specimen. If you can't see them, send rows=[]."}
        visible = [line for line in draft["lines"] if not line["hidden"]]
        open_rows = [row["page"] for row in draft["unread"] if not row["hidden"]]
        # Only what an earlier reply listed can be saved. What the user approved before stays, even if it is hidden now.
        ready = [n["line"] for n in draft["lines"] if not n["known"] and not n.get("skipped") and (n.get("approved") or (
            not n["hidden"] and n.get("listed") and (n["status"] == "ok" or n["line"] in checked) and not labreport.asks_specimen(n) and not labreport.waits_for_decimal(n, draft["lines"])))]
        base = {"ref": f"lab_report:{ref}", "file": "(hidden)" if draft["file_hidden"] else draft["file"], "date": draft["date"],
                "check_page": _file_url(labreport.folder(ref) / "check.html"),
                **_withheld(len(draft["lines"]) - len(visible) + len(draft["unread"]) - len(open_rows))}
        if confirming:
            if not draft["date"]:
                raise ToolError("the day of the blood draw is missing: ask the user and pass it as date. Never guess it.")
            if not ready and (gone := labreport.drop_outdated(store.vault, draft)):
                with write_txn(store.vault):
                    store.vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                                        (sources.now_iso(), "agent", "lab_report_corrected", json.dumps({"ref": ref, "withdrawn": gone})))
                left = [n["line"] for n in visible if not n["known"]]
                return {**base, "saved": True, "results": labreport.saved_count(store.vault, ref), "withdrawn": gone,
                        "already_in_the_records": [n["line"] for n in visible if n["known"]], **({"not_saved": left} if left else {}),
                        "note": "Nothing new was saved. The records already have this result from another source, so the earlier one from this report was taken out, with lines the user left out. "
                                "Nothing else was changed."}
            if not ready and visible and all(n["known"] for n in visible):
                raise ToolError("every result of this report is already in the records")
            if not ready and visible and all(n["known"] or n.get("skipped") for n in visible):
                raise ToolError("every line is left out, so nothing was changed. To take a saved report out, the user types /caduceus remove lab_report:" + ref)
            if doubtful := [n["line"] for n in draft["lines"] if n["line"] in ready and n.get("recheck") and n["line"] not in checked]:
                raise ToolError(f"line {doubtful[0]} was corrected after it had been saved, and something still speaks against it: the user "
                                "has to compare it first, then pass its number in checked. Nothing was changed.")
            if missing := [n["line"] for n in visible if n["line"] in checked and labreport.asks_specimen(n)]:
                raise ToolError(f"line {missing[0]}: ask the user whether this result is from blood, urine or something else, and pass it in "
                                "fixes, such as {\"line\": 3, \"specimen\": \"urine\"}. Nothing was changed.")
            if missing := [n["line"] for n in visible if n["line"] in checked and labreport.waits_for_decimal(n, draft["lines"])]:
                raise ToolError(f"line {missing[0]}: ask the user which sign stands before the decimals in this report and pass it as decimal_sign "
                                "(\".\" or \",\"): \"1.250\" and \"1,250\" can mean 1250 or 1.25. If a number doesn't fit the answer, pass the right one in fixes, with that sign. "
                                "Nothing was changed.")
            if not ready:
                raise ToolError("no line is ready to be saved: the user has to check the marked lines first (checked=[line numbers])")
            gone = labreport.drop_outdated(store.vault, draft)  # save() would take it out as well; the reply has to say so
            saved = labreport.save(store.vault, draft, ready)
            with write_txn(store.vault):
                store.vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                                    (sources.now_iso(), "agent", "lab_report_saved", json.dumps({"ref": ref, "results": saved})))
            left = [n["line"] for n in visible if n["line"] not in ready and not n["known"]]
            known = [n["line"] for n in visible if n["known"]]
            return {**base, "saved": True, "results": saved, **({"withdrawn": gone} if gone else {}), **({"not_saved": left} if left else {}), **({"already_in_the_records": known} if known else {}),
                    "note": f"Saved as results read from a report. The user can take them all out again with /caduceus remove lab_report:{ref}"}
        for line in draft["lines"]:
            line["listed"] = not line["hidden"]
        labreport.store(draft)
    keep = ("line", "page", *parts, "specimen", "status", "why", "other")
    # A row beside a result can be the patient's name: its words are only on the check page.
    lines = [{**{k: n[k] for k in keep if n.get(k) not in (None, [])},
              **({"why": [labreport.without_words(w) for w in n["why"]]} if n["why"] else {}),
              **({"status": "already in the records"} if n["known"] else {"status": "left out"} if n.get("skipped") else {})}
             for n in visible]
    for shown, n in zip(lines, visible):
        if n.get("printed") and n["printed"][0] != n["value"]:
            shown["printed"] = n["printed"][0]
    return {**base, "needs_confirmation": True, "lines": lines, **({"decimal_sign": sign} if sign else {}),
            "unread": [{"page": n, "lines": open_rows.count(n)} for n in sorted(set(open_rows))],
            **({"already_saved": draft["saved"]} if draft["saved"] else {}),
            **({"days_found": draft["days"]} if len(draft.get("days", ())) > 1 else {}),
            **{k: draft[k] for k in ("pages_left_out", "lines_left_out") if draft[k]},
            **({"read_before": "These are the lines of the first reading, with the corrections since; new rows are not used. To have the "
                               f"report read anew, the user first takes it out with /caduceus remove lab_report:{ref}"} if again else {}),
            "instruction": ("Nothing is saved yet. Give the user the check_page link: it shows each page in full, each line beside what was "
                            "read, and the lines that were not read. Ask the user to look at the whole page first: is each value the newest one, "
                            "and does it belong to the test beside it? That page is for the user, never open it yourself. Name every line with status=check and why, and say how many are in unread. "
                            + ("Ask if this date is the day of the blood draw" if draft["date"] else "Ask for the day of the blood draw")
                            + " and if the report is about the user. With days_found, the file holds results of several days: one date can't be "
                            "right for all of them, so save only the lines of one day and put the others in skip. "
                            + ("Some lines may not be from blood: ask the user what each is from and pass it in fixes as specimen (blood, urine, "
                               "stool ...). Without it such a line can't be saved. " if any(labreport.asks_specimen(n) for n in visible) else "")
                            + ("In some lines a point or comma can mean decimals or thousands: ask the user which sign stands before the decimals in this "
                               "report and pass it once as decimal_sign. Without it such a line can't be saved. Then show the user the new numbers, written with a "
                               "point before the decimals. If a number doesn't fit the answer, pass it in fixes with the sign the user named. "
                               if any(labreport.asks_decimal(n) for n in visible) else "")
                            + ("" if labreport.mac_available() else "Here the page has no pictures, so the user compares with the report itself. ")
                            + "Then call again with this ref and confirm=true. Lines "
                            "marked check are saved only if the user compared them with the report: put their numbers in checked, "
                            "or the user's correction in fixes. If a row may belong to a line's name, ask for the full name and pass it in fixes. "
                            "A corrected line that is still marked check needs its number in checked too, once the user compared all of it. Lines the user does not want go into skip. Never mark a line as checked yourself.")}


def _report_day(value):
    if value in (None, ""):
        return None
    try:
        day = date.fromisoformat(str(value))
    except ValueError as exc:
        raise ToolError("date must be a day, such as 2025-03-04") from exc
    if day > date.today():
        raise ToolError("that date is in the future")
    return day.isoformat()


def _consent(args: dict) -> dict:
    note = ("Consent memory records your answer and never changes visibility. Only the user changes what is "
            "shown or hidden with /caduceus privacy, hide, show, unlock or lock.")
    category, answer = args.get("category"), args.get("answer")
    if category is not None and (not isinstance(category, str) or category not in SENSITIVE):
        raise ToolError("category must be a sensitive category: " + ", ".join(sorted(SENSITIVE)))
    if answer is not None:
        if category not in SENSITIVE:
            raise ToolError("give a sensitive category when recording an answer")
        if answer not in ("yes", "no", "ask_later", "clear"):
            raise ToolError("answer must be yes, no, ask_later or clear")
    with _Store() as store, write_txn(store.vault):
        if answer == "clear":
            store.vault.execute("DELETE FROM settings WHERE key=?", (f"consent:{category}",))
        elif answer is not None:
            now = sources.now_iso()
            store.vault.execute(
                "INSERT INTO settings(key,value_json,updated_at) VALUES (?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at",
                (f"consent:{category}", json.dumps({"answer": answer, "at": now}), now))
        consent = {row["key"].partition(":")[2]: json.loads(row["value_json"])
                   for row in store.vault.execute("SELECT key,value_json FROM settings WHERE key LIKE 'consent:%'")
                   if row["key"].partition(":")[2] in SENSITIVE}
    return {"consent": consent, "note": note}


def _phenotype(ctx, args: dict) -> dict:
    marker, trait, text = (args.get(k) for k in ("marker", "trait", "text"))
    if marker is not None and not isinstance(marker, str):
        raise ToolError("marker must be an rs/i/gs id or a derived-call name")
    marker = (marker or "").strip().lower()
    if trait is not None and (not isinstance(trait, str) or len(trait) > 200):
        raise ToolError("trait must be text of at most 200 characters")
    trait = (trait or "").strip()
    if not marker and not trait:
        raise ToolError("give a marker or a trait")
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ToolError("text must contain the user's words, at most 2,000 characters")
    stance = args.get("stance")
    if stance not in ("confirms", "refutes", "unsure"):
        raise ToolError("stance must be confirms, refutes or unsure")
    now = sources.now_iso()
    with _Store() as store, write_txn(store.vault):
        gene_names = _phenotype_gene_names()
        if marker and not re.fullmatch(r"(?:rs|i|gs)\d+", marker) and marker not in gene_names:
            raise ToolError("marker must be an rs/i/gs id, a known gene or a derived-call name")
        markers = _phenotype_markers(store.vault, marker)
        categories = [Category(_marker_category(store.vault, name)) for name in markers]
        category = next((c for c in categories if c in SENSITIVE),
                        categories[0] if categories else Category.TRAIT)
        sensitive = categorize(text=trait + "\n" + text)
        if category not in SENSITIVE:
            if sensitive in SENSITIVE:
                category = sensitive
            elif any(_marker_genes().get(name) or name in gene_names for name in markers) or Category.PGX in categories:
                category = Category.PGX
        row = store.vault.execute(
            "SELECT * FROM phenotype_note WHERE marker IS ? AND trait IS ? AND stance=? AND text=? "
            "AND substr(created_at,1,10)=? ORDER BY id LIMIT 1",
            (marker or None, trait or None, stance, text, now[:10])).fetchone()
        already_saved = row is not None
        if row is None:
            cur = store.vault.execute(
                "INSERT INTO phenotype_note(marker,trait,stance,text,category,created_at) VALUES (?,?,?,?,?,?)",
                (marker or None, trait or None, stance, text, category.value, now))
            ref = cur.lastrowid
            search_index.index_doc(store.vault, kind="phenotype", ref=str(ref),
                                   title=f"{stance.capitalize()}: {trait or marker}",
                                   body=text, category=category, ts=now)
            row = store.vault.execute("SELECT * FROM phenotype_note WHERE id=?", (ref,)).fetchone()
        ref, category, now = row["id"], Category(row["category"]), row["created_at"]
        shown = _phenotype_visible(store.vault, policy_for(ctx), row)
    message = "Already saved." if already_saved else "Recorded."
    if not shown:
        return {"saved": True, "note": message + " Your privacy settings hide this note; only the user can change "
                "visibility with /caduceus."}
    return {"saved": True, "id": ref, "marker": marker or None, "trait": trait or None, "stance": stance,
            "text": text, "category": category.value, "date": now,
            **({"note": message} if already_saved else {})}


# ---------------------------------------------------------------- caduceus_capture: research watch

_WATCH_LOCK = threading.Lock()
_WATCH_PENDING: list[dict] = []   # holders for runs that finished after their tool call returned


def _filter_watch(result: dict, policy) -> dict:
    items = list(result.get("new_items") or [])
    check_words = bool(hidden_sensitive(policy))
    shown = [i for i in items if visible(policy, i.get("category", Category.RESEARCH), kind="research")
             and (not check_words or text_visible(policy, *search_index._strings(i)))]
    return {**result, "new_items": shown, **_withheld(len(items) - len(shown))}


def _watch_run(ctx, args: dict) -> dict:
    if _cfg(ctx, "research_watch", True) is False:
        return {"disabled": True, "note": "The research watch is turned off in the Caduceus settings."}
    policy = policy_for(ctx)
    with jobs.preparing():  # erase refuses while a held result is handed over, so none is delivered after an erase
        with _WATCH_LOCK:
            pending, _WATCH_PENDING[:] = list(_WATCH_PENDING), []
        if pending:
            if "error" in pending[-1]:
                return {"status": "failed", "error": pending[-1]["error"],
                        "note": "The last research watch run failed in the background after its call returned. "
                                "Nothing new was saved from it. Run the watch again."}
            return {**_filter_watch(pending[-1]["result"], policy),
                    "note": "These are from a watch run that finished in the background."}
    run_watch = _need("research.watch", "run_watch")
    default_watch = _need("research.watch", "default_watch")
    http_cls = _need("research.http", "UrllibHttp")
    get_calls = _need("genome.calls", "get_calls")
    load_pack = _need("knowledge.pack", "load_pack")
    topics = [str(t) for t in list(_cfg(ctx, "research_topics", []) or []) + _strings(args, "topics")]

    def allow(category):  # hidden medications never become search terms sent to the research services
        return medication_visible(policy, category)

    # The waiting tool call delivers the result; only a run that outlives it is kept for the next watch_run.
    # Both sides decide under the lock, so a result is delivered exactly once.
    holder: dict = {"waiting": True}

    def job():
        try:
            vault = open_vault()
            try:
                watch = default_watch(vault, topics=topics, allow=allow)
                try:
                    calls = get_calls(vault, _pack_rsids(load_pack()))
                except Exception:  # no DNA imported yet: the watch still runs, without local matching
                    calls = None
                result = run_watch(vault, watch, http=http_cls(), now=datetime.now(timezone.utc), budget=30, calls=calls,
                                   allow=allow)
            finally:
                vault.close()
        except Exception as exc:
            with _WATCH_LOCK:
                holder["error"] = type(exc).__name__
                if not holder["waiting"]:
                    _WATCH_PENDING.append(holder)
            raise
        with _WATCH_LOCK:
            holder["result"] = result
            if not holder["waiting"]:
                _WATCH_PENDING.append(holder)
        return result

    outcome = jobs.submit("research-watch", job, wait_s=WATCH_WAIT_S)
    with _WATCH_LOCK:
        holder["waiting"] = False
        finished = "result" in holder
        error = holder.get("error")
    if finished:
        return _filter_watch(holder["result"], policy)
    if error:
        raise ToolError(f"research watch failed: {error}")
    if outcome["state"] == "error":
        raise ToolError(f"research watch failed: {outcome['error']}")
    return {"status": "running",
            "note": "The research watch is still fetching. Its results come with the next watch_run."}


# ---------------------------------------------------------------- caduceus_capture: settings and the rest

def _oura_status(vault, policy):
    row = vault.execute(
        "SELECT status, COALESCE(finished_at,started_at) AS date FROM import_run WHERE parser='oura_sync' "
        "ORDER BY id DESC LIMIT 1").fetchone()
    return {**oura_auth.status(), "last_sync": dict(row) if row else None, "extension": oura_views.status(policy)}


def _settings(ctx) -> dict:
    from .health.conduit import conduit_available
    from .health.eva01 import eva01_available
    from .registration import phone_plugin_loaded

    policy = policy_for(ctx)
    state = getattr(ctx, "_caduceus_phone_declarations", None)
    observed = state.last_observed if state is not None else ()
    phone = {"apps": [], "backfill_days": _backfill_days(ctx, "phone")}
    try:
        for plugin, tool, label in _phone_apps(ctx):
            loaded = phone_plugin_loaded(ctx, plugin)
            phone["apps"].append({"plugin": plugin, "tool": tool, "label": label, "loaded": loaded,
                                  "declared": loaded and (plugin, tool) in observed})
    except ToolError as exc:
        phone["error"] = str(exc)
    if phone["apps"]:
        phone["note"] = "Declared reflects answers to the most recent phone sync. Each sync checks again."
    with _Store() as store:
        v = store.vault
        clinical_replay = _need("health.replay", "settings")(v)
        oura = _oura_status(v, policy)
        counts = {
            "files": _count(v, "SELECT count(*) FROM source_artifact"),
            "dna_callsets": _count(v, "SELECT count(*) FROM callset"),
            "variant_report_records": _count(
                v, "SELECT count(*) FROM annotation_snapshot WHERE kind IN ('snp','genoset')"),
            **_lane(_need("health.fhir", "observation_counts"), v),
            "conditions": _count(v, "SELECT count(*) FROM condition"),
            "medications": _count(v, "SELECT count(*) FROM medication_event"),
            # A "no known allergies" statement is not an allergy.
            **{name: _count(v, f"SELECT count(*) FROM health_history WHERE kind='{kind}' "
                               "AND json_extract(details_json,'$.none_known') IS NULL")
               for name, kind in (("allergies", "allergy"), ("procedures", "procedure"))},
            "notes": _count(v, "SELECT count(*) FROM journal"),
            "research_items": _count(v, "SELECT count(*) FROM research_item"),
        }
    return {**policy.describe(), "research_watch": _cfg(ctx, "research_watch", True),
            "research_topics": _cfg(ctx, "research_topics", []), "vault_hint": _cfg(ctx, "vault_hint", True),
            "data_dir": str(data_dir()), "counts": counts, "clinical_replay": clinical_replay,
            "health_sources": {"conduit": {"available": conduit_available(ctx)},
                               "eva01": {"available": eva01_available(ctx)}, "phone": phone, "oura": oura,
                               "hae": {"server": _hae_server(ctx)},
                               "sync_sources": _sync_sources(ctx), "source_preference": _preference(ctx)[0]},
            "note": ("The vault stays on this machine; tools return only slices of it. Only the user can change "
                     "privacy settings, with /caduceus privacy, hide, show, unlock or lock.")}


_CAPTURE_OPS = ("import", "sync", "status", "medication", "journal", "watch_run", "settings", "brief", "sources")
_CAPTURE_OPS += ("consent", "phenotype", "session_plan", "replay", "allergy", "procedure", "lab_report")


def capture_tool(ctx, args: dict) -> dict:
    op = args.get("op")
    if op not in _CAPTURE_OPS:
        raise ToolError("op must be one of " + ", ".join(_CAPTURE_OPS))
    if op == "session_plan":
        return _need("session_plan", "session_plan")(ctx, args)
    if op == "replay":
        return _replay()
    if op == "import":
        return _import(args, ctx=ctx)
    if op == "sync":
        return _bound_sync(ctx, args)
    if op == "medication":
        return _medication(ctx, args)
    if op == "journal":
        return _journal(ctx, args)
    if op in ("allergy", "procedure"):
        return _history(ctx, op, args)
    if op == "lab_report":
        return _lab_report(ctx, args)
    if op == "consent":
        return _consent(args)
    if op == "phenotype":
        return _phenotype(ctx, args)
    if op == "watch_run":
        return _watch_run(ctx, args)
    if op == "settings":
        if "phone_apps" in args:
            raise ToolError("Change phone_apps in config.yaml under plugins.entries.caduceus.settings.")
        return _settings(ctx)
    if op == "brief":
        policy = policy_for(ctx)
        with _Store() as store:
            note = _refresh_rollups(store, ctx) if allowed(policy, Category.WELLNESS) else None
            path = _need("brief", "write_brief")(store.vault, store.samples, reports_dir(), policy=policy,
                                                specialty=args.get("specialty", "general"),
                                                questions=args.get("questions", []))
        result = {**_file_url(path), "note": "Your health brief was written on this machine. Open it in a browser."}
        if note:
            result["rebuilding"] = _BRIEF_NOTES[note]
        return result
    with _Store() as store:
        if op == "status":
            if args.get("run_id") not in (None, ""):
                info = sources.run_info(store.vault, _int(args, "run_id", 0, 1, 2**62))
                if info is None:
                    raise ToolError("no import run with that id")
                return info
            return {"recent_imports": sources.recent_runs(store.vault, 10)}
        rows = [dict(r) for r in store.vault.execute(
            "SELECT id, kind, original_name AS file, size_bytes, added_at FROM source_artifact ORDER BY id DESC")]
    return {"files": rows}


# ---------------------------------------------------------------- /caduceus

_HELP = ("/caduceus [status] | privacy [open|standard] | hide <category> | show <category> | unlock <category> | "
         "lock <category> | imports | demo | remove <entry> [confirm <code>] | erase [confirm <code>] | oura connect|finish <url>|status|disconnect | help.\n"
         "Categories: " + ", ".join(c.value for c in Category) + ".\n"
         "Type these in Hermes chat; there is no `hermes caduceus` shell command.\n"
         "Ask your agent to import a file by its path, or to answer questions from your DNA, Apple Health and records.")


# "confirm" alone would not show that somebody has seen what goes. So a deletion needs a random code that only the preview shows.
# Each code is good for one target, and for a single entry only in the state that was shown.
_CODES: dict[tuple[str, str], tuple[str, str, float]] = {}
_CODES_LOCK = threading.Lock()
_CODE_SECONDS = 600


def _new_code(target: str, state: str = "") -> str:
    code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ") for _ in range(6))
    with _CODES_LOCK:
        _CODES[str(data_dir()), target] = (code, state, time.monotonic() + _CODE_SECONDS)
    return code


def _code_fits(target: str, given: str | None, state: str = "") -> bool:
    """Every try uses up the open code, so nothing can be guessed or repeated."""
    with _CODES_LOCK:
        code, shown, until = _CODES.pop((str(data_dir()), target), ("", "", 0.0))
    return bool(given and code) and given.upper() == code and shown == state and time.monotonic() < until


def _erase_typed(ctx, code: str | None) -> str:
    """/caduceus erase: `_erase` runs with the code its preview showed; *code* is None without the word confirm."""
    fits = _code_fits("erase", code)
    if code is not None and not fits and not _erase_targets(data_dir()):
        with jobs.erasing() as free:  # nothing is stored; `_erase` would also delete what has just arrived without a code
            if free and not _erase_targets(data_dir()):
                with _WATCH_LOCK:
                    _WATCH_PENDING.clear()
                _CLINICAL_REPLAY_FINISHED.clear()
                oura_auth.cancel_connect()
                return _NOTHING_TO_ERASE
        if not free:
            return ("An import or another Caduceus request is still running, and nothing is stored yet. Wait until it finishes, "
                    "then type /caduceus erase again.")
    if not fits:
        try:
            text = _erase(ctx, confirm=False)
        except Exception:  # a vault too damaged to be counted is the one that most needs erasing
            text = (f"This deletes everything Caduceus stored on this machine in {data_dir()}, and your Oura connection. Its content "
                    "can't be listed. Your Caduceus settings and your /blueprint schedules stay. "
                    "It cannot be undone. To erase it, run: /caduceus erase confirm")
        return (("That code is not valid. Nothing was erased.\n" if code else "") + text
                + (f" {_new_code('erase')}" if text.endswith("/caduceus erase confirm") else ""))
    return _erase(ctx, confirm=True).replace("/caduceus erase confirm again", "/caduceus erase again")


def _remove_entry(ctx, ref: str, *, code: str | None) -> str:
    """/caduceus remove: the only way in Caduceus to delete an allergy or operation the user added."""
    from .health import history

    kind, _, key = ref.strip().lower().partition(":")
    if kind == "lab_report":
        return _remove_report(ctx, ref, key, code)
    with _Store() as store, write_txn(store.vault):
        vault = store.vault
        row = vault.execute("SELECT * FROM health_history WHERE id=? AND kind=?", (int(key), kind)).fetchone() if (
            kind in ("allergy", "procedure") and re.fullmatch(r"[0-9]{1,15}", key)) else None
        if row is None:
            return f"There is no entry {ref!r}. Ask your agent for it: it looks like allergy:3, procedure:5 or lab_report:0123456789abcdef."
        if not history.shown(policy_for(ctx), row):
            return ("Your privacy settings hide this entry. /caduceus unlock <category> or /caduceus show <category> makes it "
                    "visible again; /caduceus help lists the categories.")
        if row["source"] != "user":
            return "This entry came from an imported file, so it can't be removed here. Only entries you added can."
        target, state = f"{kind}:{row['id']}", json.dumps(list(row))
        if not _code_fits(target, code, state):
            return (("That code is not valid, or the entry has changed since. Nothing was removed.\n" if code else "")
                    + history.body(history.entry_of(row)) + "\nRemoving it can't be undone, and its earlier versions go too. "
                    f"To remove it, type: /caduceus remove {target} confirm {_new_code(target, state)}")
        history.remove(vault, row)
        vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                      (sources.now_iso(), "user", f"{kind}_removed", json.dumps({"ref": target})))
    return f"Removed. {row['name']} is no longer stored in Caduceus."


def _remove_report(ctx, typed: str, ref: str, code: str | None) -> str:
    """Take a lab report out again: its saved results, the kept copy and the check page."""
    from .health import labreport

    if not re.fullmatch(r"[0-9a-f]{16}", ref) or not labreport.has_draft(ref):
        return f"There is no lab report {typed!r}. Ask your agent for it: it looks like lab_report:0123456789abcdef."
    with _REPORT_LOCK, _Store() as store:
        if not labreport.has_draft(ref):  # taken out in another chat just now
            return f"There is no lab report {typed!r} any more."
        draft, target = labreport.load(ref), f"lab_report:{ref}"
        name = draft["file"] if text_visible(policy_for(ctx), draft["file"]) else "(hidden)"
        saved, state = labreport.saved_count(store.vault, ref), json.dumps(draft, sort_keys=True)
        if not _code_fits(target, code, state):
            return (("That code is not valid, or the report has changed since. Nothing was removed.\n" if code else "")
                    + f"Lab report: {name}\nThis removes the {saved} results saved from it, the kept copy and the check page. A result "
                    "that a hospital's file states too stays. If another lab report has the same results, have that one read again "
                    "afterwards. It can't be undone; your own file is not touched. "
                    f"To remove it, type: /caduceus remove {target} confirm {_new_code(target, state)}")
        try:
            gone = labreport.remove(store.vault, draft)
        except (OSError, sqlite3.Error) as exc:
            return f"Not everything could be removed ({type(exc).__name__}). Type /caduceus remove {target} again."
        with write_txn(store.vault):
            store.vault.execute("INSERT INTO audit_event(ts, actor, action, detail_json) VALUES (?,?,?,?)",
                                (sources.now_iso(), "user", "lab_report_removed", json.dumps({"ref": ref, "results": gone})))
    return (f"Removed. This lab report states nothing any more: its {gone} saved results, the kept copy and the check page are gone. "
            "A result that another record states too is still there under that record.")


def _category_list(ctx, key) -> list[str]:
    raw = _cfg(ctx, key, []) or []
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set)):
        return []
    return sorted({str(x).strip().lower() for x in raw if str(x).strip()})


def _change_category(ctx, sub: str, name: str) -> str:
    try:
        cat = Category(name.lower())
    except ValueError:
        return f"Unknown category {name!r}. Categories: " + ", ".join(c.value for c in Category) + "."
    key = "hidden_categories" if sub in ("hide", "show") else "unlocked_categories"
    current = set(_category_list(ctx, key))
    if sub in ("hide", "unlock"):
        current.add(cat.value)
    else:
        current.discard(cat.value)
    ctx.set_config(key, sorted(current))
    policy = policy_for(ctx)
    state = "shown" if allowed(policy, cat) else "hidden"
    return f"{cat.value} is now {state} (privacy level {policy.level})."


DEMO_MARKERS = 600_000
_DEMO_LOCK = threading.Lock()


def _demo(ctx) -> str:
    with jobs.preparing():  # /caduceus erase refuses until the demo files are written and the import has started
        return _start_demo(ctx)


def _start_demo(ctx) -> str:
    from .demo.persona import write_persona

    names = ("persona-23andme-v5.zip", "persona-variant-report.zip", "persona-apple-health.zip")
    separate = ("To try the demo, create a separate Hermes profile (`hermes profile create caduceus-try`), "
                "install Caduceus in it, and run /caduceus demo there.")
    with _DEMO_LOCK:
        with _Store() as store:
            rows = store.vault.execute("SELECT id, original_name FROM source_artifact ORDER BY id").fetchall()
            finishing = bool(rows)
            if rows:
                if not all(r['original_name'] in names for r in rows):
                    noun = "file" if len(rows) == 1 else "files"
                    return (f"Your vault already holds {len(rows)} imported {noun}, "
                            f"so the demo persona would mix with your data. {separate}")
                artifacts = [sources.get_source(store.vault, r['id']) for r in rows]
                stored_names = {r['original_name'] for r in rows}
                complete = stored_names == set(names) and all(
                    store.vault.execute("SELECT 1 FROM import_run WHERE source_id=? AND status='succeeded'",
                                        (src.id,)).fetchone() for src in artifacts)
                if complete:
                    return 'The demo persona is already in this vault. Ask your agent: “Why isn\'t my Ozempic working?”'
                if stored_names != set(names):
                    files = write_persona(data_dir() / "demo-files", markers=DEMO_MARKERS)
                    artifacts.extend(sources.store_source(store.vault, path, sources.sniff_kind(path))[0]
                                     for path in files.values() if path.name not in stored_names)
            else:
                medications = store.vault.execute("SELECT count(*) FROM medication_event").fetchone()[0]
                notes = store.vault.execute("SELECT count(*) FROM journal").fetchone()[0]
                history = store.vault.execute("SELECT count(*) FROM health_history").fetchone()[0]
                if medications or notes or history:
                    med_word = "medication" if medications == 1 else "medications"
                    note_word = "note" if notes == 1 else "notes"
                    return (f"Your vault already holds records you added ({medications} {med_word}, {notes} {note_word}"
                            f"{f', {history} allergy or operation entries' if history else ''}), "
                            f"so the demo persona would mix with your data. {separate}")
                files = write_persona(data_dir() / "demo-files", markers=DEMO_MARKERS)
                artifacts = [sources.store_source(store.vault, path, sources.sniff_kind(path))[0]
                             for path in files.values()]
            artifacts.sort(key=lambda src: names.index(src.original_name))

    preference = _preference(ctx)[0]

    def run():
        with _Store() as store:
            results = []
            for src in artifacts:
                module, name, dbs = _IMPORTERS[src.kind]
                importer = _need(module, name)
                result = (importer(store.samples, store.vault, src, preference=preference) if dbs == "both"
                          else importer(store.vault, src))
                results.append(result.as_dict())
            return results

    outcome = jobs.submit("demo:" + artifacts[0].sha256, run, wait_s=0)
    if outcome['state'] == 'busy':
        return "The demo persona is still importing. Check with /caduceus imports."
    if finishing:
        return ('Finishing the demo persona\'s import in the background. Check with /caduceus imports, '
                'then ask your agent: “Why isn\'t my Ozempic working?”')
    return ('Loading the demo persona (an invented person, not real data) in the background. '
            'It takes about a minute. Check with /caduceus imports. Then ask your agent: '
            '“Why isn\'t my Ozempic working?” or “Would Mounjaro be different for me?”')


# Only what Caduceus itself creates: both databases with SQLite's side files, copied sources, reports, demo files.
# Side files go before their database, so a failed delete never leaves a journal beside a new database.
_ERASE_FILES = tuple(name + suffix for name in ("vault.db", "samples.db")
                     for suffix in ("-wal", "-shm", "-journal", "-hae-lock", ""))
_NOTHING_TO_ERASE = "There is nothing to erase: Caduceus has no files on this machine yet."
_ERASE_DIRS = ("sources", "reports", "demo-files", "oura")


def _erase_targets(root: Path) -> list[Path]:
    return [root / name for name in _ERASE_FILES + _ERASE_DIRS if os.path.lexists(root / name)]


def _tree_bytes(path: Path) -> int:
    try:
        if path.is_symlink() or not path.is_dir():
            return path.lstat().st_size
    except OSError:
        return 0
    total = 0
    for folder, _dirs, files in os.walk(path):  # os.walk does not descend into symlinked folders
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except OSError:
                pass
    return total


def _size_text(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB" if n >= 100_000 else f"{n / 1000:.0f} KB"


def _erase_schedules(ctx) -> str:
    return ("Schedules armed with /blueprint keep running: the next research watch starts a new vault; "
            f"the next Health Auto Export sync imports the last {_hae_backfill_days(ctx)} days again; "
            "Oura sync needs a new connection; the daily check finds nothing until data returns.")


def _observation_counts_text(counts) -> str:
    return (f"{counts['observations']} observations ({counts['lab_results']} lab results, "
            f"{counts['vital_signs']} vital signs, {counts['other_observations']} other)")


def _erase_preview(ctx, root: Path) -> str:
    targets = _erase_targets(root)
    if not targets:
        return _NOTHING_TO_ERASE
    size = _size_text(sum(_tree_bytes(t) for t in targets))
    what = "your imported files and their copies, DNA calls, health samples, records, notes, research items and reports"
    vault_file = root / "vault.db"
    if vault_file.is_file() and not vault_file.is_symlink():  # never open (or migrate) a database a link points to
        try:
            c = _settings(ctx)["counts"]
        except (sqlite3.Error, OSError):  # a damaged vault still gets the plain wording
            c = None
        if c is not None:
            n = {key: value or 0 for key, value in c.items()}  # a missing table counts as none
            what = (f"{n['files']} imported files with their copies, {n['dna_callsets']} DNA callsets, "
                    f"{n['variant_report_records']} variant report records, {_observation_counts_text(n)}, "
                    f"{n['medications']} medications, {n['allergies']} allergies or intolerances, "
                    f"{n['procedures']} operations or procedures, {n['notes']} notes, {n['research_items']} research items, "
                    "every health sample, the reports and the demo files")
    return (f"This deletes everything Caduceus stored on this machine: {what} ({size} in {root}). "
            f"This also removes your Oura connection. Your Caduceus settings stay. {_erase_schedules(ctx)} "
            "It cannot be undone. To erase it, run: /caduceus erase confirm")


def _erase(ctx, confirm: bool) -> str:
    """The user's own command (tools never call it): preview first, delete only with `confirm`."""
    root = data_dir()
    if not confirm:
        return _erase_preview(ctx, root)
    with jobs.erasing() as free:
        # Never open a _Store here: it would wait for its own erase to finish.
        if not free:
            return ("An import, the demo, a research watch, a summary rebuild or another Caduceus request is still running. "
                    "Wait until it finishes (/caduceus imports shows imports), then run /caduceus erase confirm again.")
        with _WATCH_LOCK:  # even an empty vault or a failed delete must discard the old watch result
            _WATCH_PENDING.clear()
        _CLINICAL_REPLAY_FINISHED.clear()  # and a held replay result, which described the erased vault
        oura_auth.cancel_connect()
        targets = _erase_targets(root)
        if not targets:
            return _NOTHING_TO_ERASE
        size = _size_text(sum(_tree_bytes(t) for t in targets))
        links = [t.name for t in targets if t.is_symlink()]
        for target in targets:
            try:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            except OSError as exc:
                return (f"Could not delete {target.name} ({type(exc).__name__}); nothing after it was removed. "
                        f"Run /caduceus erase confirm again, or delete the folder {root} yourself.")
        left = sorted(p.name for p in root.iterdir()) if root.is_dir() else []
    note = f" Left in place because Caduceus did not create them: {', '.join(left[:5])}." if left else ""
    if links:
        note += (f" {', '.join(links)} {'was a link' if len(links) == 1 else 'were links'}: only the link was removed, "
                 "not what it points to.")
    return (f"Erased the Caduceus vault ({size}) from {root}.{note} Your settings are unchanged. "
            f"{_erase_schedules(ctx)}")


def _oura_command(ctx, parts):
    action = parts[0].lower() if parts else "status"
    if (action not in ("connect", "finish", "status", "disconnect") or
            len(parts[1:]) != (1 if action == "finish" else 0)):
        return "Usage: /caduceus oura connect | finish <url> | status | disconnect"
    try:
        if action == "connect":
            link = oura_auth.start_connect(ctx)
            return (f"{link}\nOpen this link in a browser on this computer and approve access. The page will say "
                    "when Caduceus is connected. If it doesn't load because Hermes runs on another machine, "
                    "copy the address and run /caduceus oura finish <address>.")
        if action == "finish":
            return oura_auth.finish_connect(parts[1])
        if action == "disconnect":
            return oura_auth.delete_token()
    except oura_auth.OuraAuthError as exc:
        return str(exc)
    with _Store() as store:
        status = _oura_status(store.vault, policy_for(ctx))
    extension_line = oura_views.status_line(status["extension"])
    last = status["last_sync"]
    last_sync = f"Last sync {last['status']} on {last['date'][:10]}." if last else "No Oura sync yet."
    if not status["connected"]:
        return f"{oura_auth.CONNECT_FIRST} {last_sync}" + extension_line
    seconds = status["expires_in_s"]
    expiry = "has expired"
    if seconds:
        unit, scale = ("hour", 3600) if seconds >= 3600 else ("minute", 60)
        amount = max(1, round(seconds / scale))
        expiry = f"expires in about {amount} {unit if amount == 1 else unit + 's'}"
    connection = oura_auth.RECONNECT if status["needs_reconnect"] else "Oura is connected."
    return f"{connection} Scopes: {', '.join(status['scopes']) or 'none recorded'}. The access token {expiry}. {last_sync}" + extension_line


def command(ctx, raw: str) -> str:
    parts = raw.strip().split()
    sub = parts[0].lower() if parts else "status"
    if sub == "oura":
        return _oura_command(ctx, parts[1:])
    if sub == "demo":
        if len(parts) != 1:
            return "Usage: /caduceus demo"
        return _demo(ctx)
    if sub == "privacy":
        if len(parts) > 2:
            return "Usage: /caduceus privacy [open|standard]"
        if len(parts) > 1:
            level = parts[1].lower()
            if level not in ("open", "standard"):
                return "The privacy level must be open or standard."
            ctx.set_config("privacy_level", level)
            return f"Caduceus privacy level set to {level}."
        info = policy_for(ctx).describe()
        return (f"Privacy level: {info['privacy_level']}. Hidden: {', '.join(info['hidden_categories']) or 'none'}. "
                f"Sensitive categories shown: {', '.join(info['sensitive_categories_shown']) or 'none'}.")
    if sub in ("hide", "show", "unlock", "lock"):
        if len(parts) != 2:
            return f"Usage: /caduceus {sub} <category>"
        return _change_category(ctx, sub, parts[1])
    if sub == "imports":
        with _Store() as store:
            runs = sources.recent_runs(store.vault, 8)
        if not runs:
            return "No imports yet."
        return "\n".join(f"#{r['import_run_id']} {r['file']} ({r['kind']}): {r['status']}" for r in runs)
    if sub == "remove":
        if not 2 <= len(parts) <= 4 or (len(parts) > 2 and parts[2].lower() != "confirm"):
            return "Usage: /caduceus remove <entry> [confirm <code>], for example /caduceus remove allergy:3. Your agent can name the entry."
        return _remove_entry(ctx, parts[1], code=parts[3] if len(parts) == 4 else None)
    if sub == "erase":
        if len(parts) > 3 or (len(parts) > 1 and parts[1].lower() != "confirm"):
            return "Usage: /caduceus erase [confirm <code>]"
        return _erase_typed(ctx, code=parts[2] if len(parts) == 3 else "" if len(parts) == 2 else None)
    if sub == "help":
        return _HELP
    if sub != "status":
        return f"Unknown command {parts[0]!r}.\n{_HELP}"
    info = _settings(ctx)
    c = info["counts"]
    return (f"Caduceus: {c['files']} files, {c['dna_callsets'] or 0} DNA callsets, {c['variant_report_records'] or 0} "
            f"variant report records, {_observation_counts_text(c)}, {c['medications']} medications, "
            f"{c['notes']} notes. Privacy level: {info['privacy_level']}. /caduceus help lists the commands.")
