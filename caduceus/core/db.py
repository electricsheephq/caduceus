"""SQLite connections, schema files and the single-writer rule (WAL, so readers never wait).

``vault.db`` holds provenance, genome, records, research and the search index; ``samples.db`` holds
bulky Apple Health samples. Schema files live in ``schema/vault/`` and ``schema/samples/``, are
applied in name order, and must be idempotent (``IF NOT EXISTS`` everywhere).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent / "schema"
SCHEMA_VERSION = "1"
_WRITE = threading.RLock()


def connect(path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:  # some network filesystems refuse WAL; rollback journal still works
        pass
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def apply_schema(conn: sqlite3.Connection, kind: str) -> None:
    with _WRITE:
        for path in sorted((SCHEMA / kind).glob("*.sql")):
            conn.executescript(path.read_text(encoding="utf-8"))


def open_vault(path=None) -> sqlite3.Connection:
    from .paths import vault_path

    conn = connect(path or vault_path())
    apply_schema(conn, "vault")
    _migrate_vault(conn)
    with write_txn(conn):
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        conn.execute(
            "INSERT OR IGNORE INTO subject(id, label, created_at) "
            "VALUES (1, 'me', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))"
        )
    return conn


def _migrate_vault(conn: sqlite3.Connection) -> None:
    """Columns added after a vault was created. CREATE TABLE IF NOT EXISTS never adds them to an existing table."""
    with write_txn(conn):
        # A virtual source has many successful syncs; file imports still succeed only once per parser version.
        index_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='import_run_once'").fetchone()
        if index_sql and any(parser not in index_sql[0] for parser in ("oura_sync", "eva01_sync", "phone_sync")):
            conn.execute("DROP INDEX import_run_once")
            conn.execute("CREATE UNIQUE INDEX import_run_once ON import_run(source_id,parser,parser_version) "
                         "WHERE status='succeeded' AND parser NOT IN "
                         "('hae_sync', 'conduit_sync', 'eva01_sync', 'phone_sync', 'oura_sync')")
        if "comparison_json" not in {row[1] for row in conn.execute("PRAGMA table_info(callset)")}:
            conn.execute("ALTER TABLE callset ADD COLUMN comparison_json TEXT NOT NULL DEFAULT '[]'")
        if "recorded" not in {row[1] for row in conn.execute("PRAGMA table_info(condition)")}:
            conn.execute("ALTER TABLE condition ADD COLUMN recorded TEXT")
        if not conn.execute("SELECT 1 FROM settings WHERE key='migration:fhir_uncoded_names_v1'").fetchone():
            from ..health.fhir import _observation_key, _observation_value, _other_value

            for row in conn.execute("SELECT id,name,effective_at,value_num,value_text,unit,raw_json FROM observation "
                                    "WHERE source='fhir' AND code_system IS NULL AND code IS NULL").fetchall():
                num, text, unit = row["value_num"], row["value_text"], row["unit"]
                document = json.loads(row["raw_json"] or "{}")
                part = (document.get("component") or [document])[0]
                if any(key.startswith("value") for key in part):
                    num, text, unit = _observation_value(part)
                    if (num, text) == _other_value(part):
                        num = text = None  # no value in the columns yet: fill_other_values gives the row both
                key = _observation_key(None, None, row["effective_at"], num, text, unit, False, row["name"])
                # A colliding row keeps its old key and all its data.
                conn.execute("UPDATE OR IGNORE observation SET dedupe_key=? WHERE id=?", (key, row["id"]))
            conn.execute("INSERT INTO settings(key,value_json,updated_at) "
                         "VALUES ('migration:fhir_uncoded_names_v1','true',strftime('%Y-%m-%dT%H:%M:%SZ','now'))")

        # New vaults have no historical clinical sources. Existing ones must explicitly replay.
        from ..health.replay import inventory, mark

        if not conn.execute("SELECT 1 FROM settings WHERE key='clinical_replay'").fetchone() and not inventory(conn):
            mark(conn, [])
        if not conn.execute("SELECT 1 FROM settings WHERE key='migration:report_search_fields_v2'").fetchone():
            skipped = _reindex_reports(conn)
            conn.execute("INSERT INTO settings(key,value_json,updated_at) "
                         "VALUES ('migration:report_search_fields_v2',?,strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
                         (json.dumps({"skipped_invalid_json": skipped}),))
        if not conn.execute("SELECT 1 FROM settings WHERE key='migration:observation_search_ranges_v1'").fetchone():
            _reindex_observation_ranges(conn)
            conn.execute("INSERT INTO settings(key,value_json,updated_at) "
                         "VALUES ('migration:observation_search_ranges_v1','true',strftime('%Y-%m-%dT%H:%M:%SZ','now'))")
        if conn.execute("SELECT 1 FROM observation LIMIT 1").fetchone() and not conn.execute(
                "SELECT 1 FROM settings WHERE key='migration:fhir_other_values_v1'").fetchone():
            from ..health.fhir import fill_other_values

            fill_other_values(conn)
            conn.execute("INSERT INTO settings(key,value_json,updated_at) "
                         "VALUES ('migration:fhir_other_values_v1','true',strftime('%Y-%m-%dT%H:%M:%SZ','now'))")

    def has_column():
        return "category" in {row[1] for row in conn.execute("PRAGMA table_info(medication_event)")}

    if has_column():
        return
    from .policy import SENSITIVE, medication_category

    sensitive = {c.value for c in SENSITIVE}
    with write_txn(conn):
        if has_column():  # another connection migrated it while this one waited for the lock
            return
        conn.execute("ALTER TABLE medication_event ADD COLUMN category TEXT NOT NULL DEFAULT 'medication'")
        for row in conn.execute("SELECT id, drug, brand, source FROM medication_event").fetchall():
            category = medication_category("\n".join(str(x) for x in (row[1], row[2]) if x)).value
            ref = f"user:{row[0]}" if row[3] == "user" else str(row[0])
            indexed = conn.execute("SELECT category FROM search_doc WHERE kind='medication' AND ref=?", (ref,)).fetchone()
            if indexed and indexed[0] in sensitive:
                category = indexed[0]  # the index already filed it under a sensitive category: it keeps it
            conn.execute("UPDATE medication_event SET category=? WHERE id=?", (category, row[0]))
            if indexed and indexed[0] != category:  # the search index follows, so search and fetch agree
                conn.execute("UPDATE search_doc SET category=? WHERE kind='medication' AND ref=?", (category, ref))


def _reindex_reports(conn):
    from .policy import Category, SENSITIVE
    from .search import index_doc
    from ..health.fhir import (MAX_NARRATIVE, report_conclusion, report_has_stripped_text, report_narrative,
                               report_privacy_category, report_search_body)

    skipped = 0
    rows = conn.execute(
            "SELECT r.id,r.name,r.conclusion,r.narrative,r.effective_at,r.category,r.raw_json,d.category AS indexed "
            "FROM clinical_report r LEFT JOIN search_doc d ON d.kind='report' AND d.ref=CAST(r.id AS TEXT)").fetchall()
    for row in rows:
        try:
            resource = json.loads(row["raw_json"])
        except (TypeError, ValueError, RecursionError):
            resource = None
        if not isinstance(resource, dict):
            skipped += 1
            continue
        metadata = resource.get("_caduceus")
        attachments = metadata.get("attachments") if isinstance(metadata, dict) else None
        rebuild = not report_has_stripped_text(attachments)
        conclusion = report_conclusion(resource)
        narrative = report_narrative(resource) if rebuild else row["narrative"]
        candidate = report_privacy_category(row["name"], conclusion, narrative, resource, attachments)
        if rebuild:
            narrative = narrative[:MAX_NARRATIVE]
        category = row["category"]
        if category == Category.RECORDS:
            if row["indexed"] in SENSITIVE:
                category = row["indexed"]
            elif candidate in SENSITIVE:
                category = candidate.value
        if (category, conclusion, narrative) != (row["category"], row["conclusion"], row["narrative"]):
            conn.execute("UPDATE clinical_report SET category=?,conclusion=?,narrative=? WHERE id=?",
                         (category, conclusion, narrative, row["id"]))
        # Preserve a prior sensitive index category, even if the stored row has a different one.
        indexed = row["indexed"] if row["indexed"] in SENSITIVE else category
        index_doc(conn, kind="report", ref=str(row["id"]), title=row["name"],
                  body=report_search_body(row["name"], conclusion, narrative), category=indexed, ts=row["effective_at"])
    return skipped


def _reindex_observation_ranges(conn):
    from .search import observation_search_body

    rows = conn.execute("SELECT id,body FROM search_doc WHERE kind='observation' AND instr(body,?) > 0",
                        ('"referenceRange"',)).fetchall()
    for row in rows:
        body = observation_search_body(row["body"])
        if body != row["body"]:
            conn.execute("UPDATE search_doc SET body=? WHERE id=?", (body, row["id"]))


def open_samples(path=None) -> sqlite3.Connection:
    from .paths import samples_path

    conn = connect(path or samples_path())
    apply_schema(conn, "samples")
    _migrate_samples(conn)
    from ..health.oura_ext import copy_v060
    copy_v060(conn)
    return conn


def _migrate_samples(conn: sqlite3.Connection) -> None:
    def has_column():
        return "provider" in {row[1] for row in conn.execute("PRAGMA table_info(sample)")}

    if not has_column():
        with write_txn(conn):
            if not has_column():
                conn.execute("ALTER TABLE sample ADD COLUMN provider TEXT NOT NULL DEFAULT 'apple'")


def db_dir(conn: sqlite3.Connection) -> Path:
    """The directory of the connection's main database file (sources and reports live beside it)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            if not row[2]:
                raise ValueError("an in-memory database has no directory")
            return Path(row[2]).parent
    raise ValueError("no main database")


@contextmanager
def write_txn(conn: sqlite3.Connection):
    """One writer per process. Joins a transaction already open on the same connection."""
    with _WRITE:
        if conn.in_transaction:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
