"""The search index: one ``search_doc`` row per searchable record, mirrored into FTS5 by triggers.

Writers call ``index_doc`` inside their own write transaction. ``search`` filters every hit through
the privacy policy and reports how many it withheld, never what they were.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager

from .policy import Category, Policy, hidden_sensitive, text_checker, text_visible, visible

_TOKEN = re.compile(r"[\w][\w.'*-]*", re.UNICODE)
KINDS = ("annotation", "assertion", "research", "observation", "condition", "medication", "report", "journal", "finding", "pgx", "phenotype",
         "allergy", "procedure")


def _strings(value) -> list[str]:
    """Every key and string in stored JSON, whatever its shape (malformed metadata is checked, not skipped).

    Returned separately, so ``text_visible`` checks each on its own: one field's last word never hides the next's topic.
    """
    found, stack = [], [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _document_strings(body):
    try:
        return _strings(json.loads(body))
    except (ValueError, RecursionError):
        return [body]


def observation_search_body(body):
    """Omit range labels from a copy, including ranges nested in component rows."""
    if '"referenceRange"' not in body:
        return body
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return body
    pending, changed = [document], False
    while pending:
        part = pending.pop()
        if isinstance(part, dict):
            ranges = part.get("referenceRange")
            for bounds in ranges if isinstance(ranges, list) else [ranges]:
                if isinstance(bounds, dict):
                    for key in ("text", "type", "appliesTo"):
                        if key in bounds:
                            del bounds[key]
                            changed = True
            pending.extend(part.values())
        elif isinstance(part, list):
            pending.extend(part)
    return json.dumps(document, sort_keys=True, separators=(",", ":")) if changed else body


def _visible(conn, policy, row, resolver, check_observation_text):
    # Reports share the records base category, and cannot repeat any currently hidden linked result or study.
    kind = row["kind"]
    if not visible(policy, row["category"], kind="observation" if kind == "report" else kind):
        return False
    if kind in ("allergy", "procedure"):
        from ..health.history import shown

        entry = conn.execute("SELECT * FROM health_history WHERE id=? AND kind=?", (row["ref"], kind)).fetchone()
        return entry is not None and shown(policy, entry)
    if kind == "condition" and hidden_sensitive(policy):
        return text_visible(policy, row["title"], *_document_strings(row["body"]))
    if kind == "observation" and check_observation_text is not None:
        from ..health.fhir import _observation_texts

        observation = conn.execute("SELECT category,name,value_num,value_text,interpretation,unit,code,code_system,raw_json "
                                   "FROM observation WHERE id=?", (row["ref"],)).fetchone()
        if (observation is not None and observation["category"] != row["category"]
                and not visible(policy, observation["category"], kind="observation")):
            return False
        body = row["body"]
        texts = {row["title"], *_document_strings(body)}
        if observation is not None:
            raw = observation["raw_json"]
            # Identical JSON already contributes all its strings. A differing row still contributes its own fields.
            document = json.loads(raw or "{}") if raw != body else None
            texts.update(_observation_texts(observation, document))
        return all(map(check_observation_text, texts))
    if kind in {"journal", "phenotype", "medication", "report", "research"} and not text_visible(
            policy, row["body"], row["title"]):
        return False
    if kind != "report":
        return True
    report = conn.execute("SELECT category,status,json_extract(raw_json,'$._caduceus') AS metadata "
                          "FROM clinical_report WHERE id=? "
                          "AND CASE WHEN json_valid(raw_json) THEN json_type(raw_json)='object' ELSE 0 END",
                          (row["ref"],)).fetchone()
    if report is None or not visible(policy, report["category"], kind="observation"):
        return False
    metadata = json.loads(report["metadata"] or "{}")
    # Fetch returns the report's status and its stored attachment metadata whole, and none of those is in the search
    # body: check all their words.
    if not text_visible(policy, *_strings(report["status"]), *_strings(metadata.get("attachments"))):
        return False
    linked = [*resolver.resolve(metadata.get("result"), broad=True),
              *resolver.resolve(metadata.get("imagingStudy"), broad=True, resource_type="ImagingStudy")]
    return (all(visible(policy, row["category"], kind="observation") for row in linked)
            and all(visible(policy, category, kind="observation")
                    for category in metadata.get("contained_categories") or ()))


def sanitize(query: object, *, max_terms: int = 16) -> str:
    """Free text to a safe FTS5 query: every token quoted (so FTS syntax in user text is inert)."""
    tokens = _TOKEN.findall(str(query or ""))[:max_terms]
    cleaned = [t.strip(".'-*") for t in tokens]
    return " ".join('"' + t.replace('"', '""') + '"' for t in cleaned if t)


def index_doc(conn: sqlite3.Connection, *, kind: str, ref: str, title: str, body: str, category, ts=None) -> None:
    """Insert or replace one searchable record. Call inside ``write_txn``."""
    if kind not in KINDS:
        raise ValueError(f"unknown search kind {kind!r}")
    category = Category(category).value
    body = body or ""
    if kind == "observation":
        body = observation_search_body(body)
    conn.execute(
        "INSERT INTO search_doc(kind, ref, title, body, category, ts) VALUES (?,?,?,?,?,?) "
        "ON CONFLICT(kind, ref) DO UPDATE SET title=excluded.title, body=excluded.body, "
        "category=excluded.category, ts=excluded.ts",
        (kind, ref, title or "", body, category, ts),
    )


def remove_doc(conn: sqlite3.Connection, *, kind: str, ref: str) -> None:
    conn.execute("DELETE FROM search_doc WHERE kind=? AND ref=?", (kind, ref))


def medication_text(conn, row) -> str:
    """All stored medication words, including FHIR note/reason text kept only in the index."""
    ref = f"user:{row['id']}" if row["source"] == "user" else str(row["id"])
    doc = conn.execute("SELECT body FROM search_doc WHERE kind='medication' AND ref=?", (ref,)).fetchone()
    return "\n".join([*(row[key] or "" for key in ("drug", "brand", "note")), doc["body"] if doc else ""])


def _query(conn, match: str, kinds, limit: int):
    sql = (
        "SELECT d.id, d.kind, d.ref, d.title, d.body, d.category, d.ts, "
        "snippet(search_fts, 1, '[', ']', '…', 16) AS snip, bm25(search_fts, 4.0, 1.0) AS score "
        "FROM search_fts JOIN search_doc d ON d.id = search_fts.rowid WHERE search_fts MATCH ?"
    )
    params: list = [match]
    if kinds:
        sql += f" AND d.kind IN ({','.join('?' * len(kinds))})"
        params += list(kinds)
    sql += " ORDER BY score LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def _not_listed(count):
    """Matches left out by the limit, so a cut list never reads as a complete one."""
    return {"not_listed": count} if count else {}


@contextmanager
def _snapshot(conn):
    """One read snapshot for a check and the rows it guards; a caller's open transaction is reused, never ended."""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if owns_transaction:
            conn.rollback()


def search(conn: sqlite3.Connection, query: object, *, policy: Policy, kinds=None, limit: int = 8, allow=None) -> dict:
    """Ranked hits allowed by *policy*; snippets and visibility checks read one snapshot."""
    with _snapshot(conn):
        return _search(conn, query, policy=policy, kinds=kinds, limit=limit, allow=allow)


def _search(conn: sqlite3.Connection, query: object, *, policy: Policy, kinds=None, limit: int = 8, allow=None) -> dict:
    """Ranked hits allowed by *policy*: all terms first, any term when that finds nothing."""
    from ..health.fhir import ReportResolver

    resolver = ReportResolver(conn)
    if isinstance(kinds, str):
        kinds = [kinds]
    kinds = [k for k in (kinds or []) if k in KINDS]
    limit = max(1, min(int(limit or 8), 25))
    match = sanitize(query)
    if not match:
        return {"results": [], "withheld": 0, "query": match}
    rows = _query(conn, match, kinds, limit * 5)
    mode = "all_terms"
    if not rows and " " in match:
        match = " OR ".join(match.split(" "))
        rows = _query(conn, match, kinds, limit * 5)
        mode = "any_term"
    results, withheld = [], 0
    check_observation_text = text_checker(policy)
    for row in rows:
        if not _visible(conn, policy, row, resolver, check_observation_text) or (allow is not None and not allow(row)):
            withheld += 1
            continue
        if len(results) < limit:
            results.append({
                "ref": f"{row['kind']}:{row['ref']}", "kind": row["kind"], "title": row["title"],
                "snippet": row["snip"], "category": row["category"], "date": row["ts"],
            })
    total = len(rows)
    if total == limit * 5:  # more rows may match than were read
        total = conn.execute("SELECT count(*) FROM search_fts JOIN search_doc d ON d.id = search_fts.rowid WHERE search_fts "
                             "MATCH ?" + (f" AND d.kind IN ({','.join('?' * len(kinds))})" if kinds else ""),
                             [match, *kinds]).fetchone()[0]
    return {"results": results, "withheld": withheld, "match": mode, **_not_listed(total - withheld - len(results))}


def browse(conn: sqlite3.Connection, *, policy: Policy, kinds, limit: int = 8, allow=None) -> dict:
    """List recorded kinds newest first; rows and visibility checks read one snapshot."""
    with _snapshot(conn):
        return _browse(conn, policy=policy, kinds=kinds, limit=limit, allow=allow)


def _browse(conn: sqlite3.Connection, *, policy: Policy, kinds, limit: int = 8, allow=None) -> dict:
    """List recorded kinds newest first, filtering and counting hidden rows before limiting visible hits."""
    from ..health.fhir import ReportResolver

    resolver = ReportResolver(conn)
    if isinstance(kinds, str):
        kinds = [kinds]
    kinds = [k for k in (kinds or []) if k in KINDS]
    limit = max(1, min(int(limit or 8), 25))
    results, withheld, rows = [], 0, []
    if kinds:
        check_observation_text = text_checker(policy) if "observation" in kinds else None
        rows = conn.execute(
            "SELECT kind, ref, title, body, category, ts FROM search_doc "
            f"WHERE kind IN ({','.join('?' * len(kinds))}) ORDER BY ts DESC, id DESC", kinds).fetchall()
        for row in rows:
            if not _visible(conn, policy, row, resolver, check_observation_text) or (allow is not None and not allow(row)):
                withheld += 1
                continue
            if len(results) < limit:
                results.append({
                    "ref": f"{row['kind']}:{row['ref']}", "kind": row["kind"], "title": row["title"],
                    "snippet": row["body"][:240], "category": row["category"], "date": row["ts"],
                })
    return {"results": results, "withheld": withheld, "match": "browse",
            **_not_listed(len(rows) - withheld - len(results))}


def _linked_rows(conn, references, *, source_ids, full_url, resource_type, policy, resolver):
    from ..health.fhir import observation_visible, stored_value

    results, withheld = [], 0
    linked = resolver.resolve(references, source_ids=source_ids, full_url=full_url, resource_type=resource_type)
    table = {"Observation": "observation", "ImagingStudy": "clinical_report"}[resource_type]
    rows = [conn.execute(f"SELECT * FROM {table} WHERE id=?", (row["id"],)).fetchone() for row in linked]
    for row in sorted((row for row in rows if row is not None), key=lambda row: (row["effective_at"] or "", row["id"])):
        kind = "observation" if resource_type == "Observation" else "report"
        shown = (observation_visible(policy, row) if kind == "observation"
                 else visible(policy, row["category"], kind="observation"))
        if not shown:
            withheld += 1
            continue
        document = json.loads(row["raw_json"] or "{}")
        # Imaging rows also return their stored status, modalities, body sites and counts: check every word in those.
        meta = document.get("_caduceus", {})
        if kind == "report" and not text_visible(
                policy, *(row[key] or "" for key in ("name", "conclusion", "narrative")), *_strings(document.get("status")),
                *(text for key in ("modalities", "body_sites", "numberOfSeries", "numberOfInstances")
                  for text in _strings(meta.get(key)))):
            withheld += 1
            continue
        result = {"ref": f"{kind}:{row['id']}", "title": row["name"], "date": row["effective_at"],
                  "category": row["category"], "status": document.get("status")}
        if resource_type == "Observation":
            result.update({key: row[key] for key in ("name", "unit", "code", "code_system")})
            result["value_num"], result["value_text"] = stored_value(row, document)
        else:
            result.update({key: meta[key] for key in ("modalities", "body_sites", "numberOfSeries", "numberOfInstances")
                           if key in meta})
        results.append(result)
    return results, withheld


def _fetch_report(conn, key, *, policy, resolver):
    from ..health.fhir import report_source_ids

    row = conn.execute("SELECT * FROM clinical_report WHERE id=?", (key,)).fetchone()
    if row is None:
        return None
    document = json.loads(row["raw_json"] or "{}")
    metadata = document.get("_caduceus", {})
    results, withheld = _linked_rows(conn, metadata.get("result"),
                                   source_ids=report_source_ids(metadata, row["source_id"]), full_url=metadata.get("full_url"),
                                   resource_type="Observation", policy=policy, resolver=resolver)
    imaging, hidden_imaging = _linked_rows(conn, metadata.get("imagingStudy"),
                                         source_ids=report_source_ids(metadata, row["source_id"]), full_url=metadata.get("full_url"),
                                         resource_type="ImagingStudy", policy=policy, resolver=resolver)
    return {"status": row["status"], "conclusion": row["conclusion"], "narrative": row["narrative"],
            "attachments": metadata.get("attachments", []), "results": results, "imaging": imaging,
            "withheld": withheld + hidden_imaging}


def fetch(conn: sqlite3.Connection, ref: str, *, policy: Policy, allow=None) -> dict | None:
    """One indexed record in full, by the ``kind:ref`` a search returned. None when absent or withheld."""
    from ..health.fhir import ReportResolver

    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN")
    try:
        resolver = ReportResolver(conn)
        kind, _, key = str(ref or "").partition(":")
        row = conn.execute(
            "SELECT kind, ref, title, body, category, ts FROM search_doc WHERE kind=? AND ref=?", (kind, key)
        ).fetchone()
        if row is None:
            return None
        check_observation_text = text_checker(policy) if kind == "observation" else None
        if not _visible(conn, policy, row, resolver, check_observation_text) or (allow is not None and not allow(row)):
            return {"ref": ref, "withheld": True, "reason": "hidden by your privacy settings"}
        result = {"ref": ref, "kind": row["kind"], "title": row["title"], "body": row["body"],
                  "category": row["category"], "date": row["ts"]}
        if kind == "observation":
            result["body"] = observation_search_body(result["body"])
        if kind == "report":
            report = _fetch_report(conn, key, policy=policy, resolver=resolver)
            if report is None:
                return None
            result.update(report)
        return result
    finally:
        if owns_transaction:
            conn.rollback()  # end our read snapshot, leaving caller-owned transactions alone
