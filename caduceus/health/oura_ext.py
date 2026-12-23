"""The separately scheduled, raw-only Oura pass and the 0.6.0 copy."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from threading import current_thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request

from ..core import jobs
from ..core.db import connect, write_txn
from ..core.paths import samples_path
from . import oura, oura_auth
from .apple import _key
from .hae import _EntryError, _date

SCOPES = {"heartrate": "heartrate", "enhanced_tag": "tag", "tag": "tag", "session": "session",
          "rest_mode_period": "daily", "sleep_time": "daily", "ring_battery_level": "ring_configuration",
          "ring_configuration": "ring_configuration", "personal_info": "personal"}
SERIES = {"heartrate": ("oura:heart_rate", "bpm"), "ring_battery_level": ("oura:ring_battery", "level")}
UNDATED = {"personal_info", "ring_configuration"}
DOCUMENTS = tuple(name for name in SCOPES if name not in SERIES)
JOB = "oura-ext"
RUN_SECONDS = 180
DAY = timedelta(days=1)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MICROSECOND = timedelta(microseconds=1)
_LOG = logging.getLogger(__name__)
_TRANSPORT_ERRORS = (OSError, HTTPException, ValueError, RecursionError, oura.OuraError)
_COPY_MARKERS = ("migration:v060_copy", "migration:v060_error")


def _now():
    return datetime.now(timezone.utc)


def timestamp_us(moment):
    return (moment - EPOCH) // MICROSECOND


@contextmanager
def read_samples(path=None):
    """Open a query-only snapshot with normal SQLite locking."""
    path = (samples_path() if path is None else path).resolve()
    if not path.is_file():
        yield None
        return
    wal = path.with_name(path.name + "-wal").is_file()
    shm = path.with_name(path.name + "-shm").is_file()
    if wal != shm:
        # A writer or recovery is between sidecar operations. Leave the file set alone.
        yield None
        return
    # Keep existing recovery files intact. If SQLite creates WAL sidecars for an idle
    # database, a read-write handle lets SQLite itself remove them on last close.
    uri = path.as_uri() + ("?mode=ro" if wal else "?mode=rw")
    try:
        db = sqlite3.connect(uri, uri=True, timeout=0.25)
    except sqlite3.OperationalError:
        yield None
        return
    with closing(db):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def read_rows(db, sql, args=()):
    if db is not None:
        try:
            return db.execute(sql, args)
        except sqlite3.OperationalError as exc:
            if not str(exc).startswith("no such table: "):
                raise
    return ()


class _Deferred(Exception):
    pass


class _Deadline(Exception):
    pass


class _Mismatch(Exception):
    pass


class ExtensionClient(oura.OuraClient):
    """Use one in-memory credential per attempt and never call a token provider."""

    def __init__(self, root, *, opener=None):
        super().__init__(None, opener=opener or oura_auth.open_request)
        self.root = root
        self.deadline = time.monotonic() + RUN_SECONDS

    def check_time(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise _Deadline
        return remaining

    def credential(self):
        saved = oura_auth.load_token(root=self.root)
        if (saved is None or saved.get("needs_reconnect") is True
                or oura_auth._seconds(saved.get("expires_at")) <= time.time() + 300):
            raise _Deferred
        return saved["access_token"]

    def page(self, collection, access, query):
        """Read one page. Retry a busy or failing Oura twice, as the core client does, within the time limit."""
        for attempt in range(3):
            try:
                return self._page_once(collection, access, query)
            except HTTPError as exc:
                with exc:
                    delay = (oura._retry_after((exc.headers or {}).get("Retry-After")) if exc.code == 429
                             else (2, 6, 0)[attempt])
                if attempt == 2 or not (exc.code == 429 or 500 <= exc.code < 600) or delay >= self.check_time():
                    raise
            self.sleep(delay)

    def _page_once(self, collection, access, query):
        url = oura.BASE_URL + collection + ("?" + urlencode(query) if query else "")
        request = Request(url, headers={"Authorization": "Bearer " + access, "Accept": "application/json",
                                        "User-Agent": oura.USER_AGENT})
        body = bytearray()
        with self.opener(request, timeout=min(10, self.check_time())) as response:
            read_chunk = getattr(response, "read1", response.read)
            while len(body) <= oura.MAX_PAGE:
                self.check_time()
                chunk = read_chunk(min(65536, oura.MAX_PAGE + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
        self.check_time()
        if len(body) > oura.MAX_PAGE:
            raise oura.OuraError("Page exceeds the read limit.")
        page = json.loads(body)
        if not isinstance(page, dict):
            raise oura.OuraError("Invalid collection page.")
        return page

    def list(self, collection, first, last, access, records):
        suffix = "datetime" if collection in SERIES else "date"
        query = {} if collection in UNDATED else {
            f"start_{suffix}": (first - DAY).isoformat(),
            f"end_{suffix}": (last + 2 * DAY).isoformat(),
        }
        seen = set()
        for _ in range(oura.MAX_PAGES):
            page = self.page(collection, access, query)
            if not isinstance(page.get("data"), list):
                raise oura.OuraError("Invalid collection page.")
            records.extend(page["data"])
            cursor = page.get("next_token")
            if cursor in (None, ""):
                return
            if not isinstance(cursor, str) or cursor in seen:
                raise oura.OuraError("Invalid or repeated page cursor.")
            seen.add(cursor)
            query["next_token"] = cursor
        raise oura.OuraError("Collection exceeded the page limit.")


def _state(db, key):
    row = next(iter(read_rows(db, "SELECT value FROM oura_ext_state WHERE key=?", (key,))), None)
    return row[0] if row else None


def copy_checked(db):
    return any(_state(db, key) is not None for key in _COPY_MARKERS)


def _set(db, key, value):
    db.execute("INSERT INTO oura_ext_state VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
               "WHERE value<>excluded.value", (key, str(value)))


def _next_seq(db):
    value = int(_state(db, "seq") or 0) + 1
    _set(db, "seq", value)
    return value


def failed_notes(db, *collections):
    """One sentence when the last pass could not read these collections."""
    states = json.loads(_state(db, "last_pass") or "{}").get("collections", {})
    failed = [name for name in collections if states.get(name) == "failed"]
    return [f"The last Oura sync could not read {' and '.join(failed)}, so data may be missing."] if failed else []


def _held(db, collection):
    return json.loads(_state(db, "held:" + collection) or "[]")


def _unfinished(db, collection):
    frontier = _state(db, "frontier:" + collection)
    held = _held(db, collection)
    return min(frontier, held[0][0]) if held else frontier


def _sha(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def account_state(recorded, observed):
    if observed is None:
        return "unverified"
    return "verified" if recorded in (None, observed) else "mismatch"


def stored_account(db):
    return _state(db, "account_id") or _state(db, "v060_account_id")


def record_early(db, today, count):
    """Remember how many records the last core sync left out because they are dated after this computer's day."""
    with write_txn(db):
        _set(db, "early_records", oura._json([str(today), count]))


def early_records(db, today):
    day, count = json.loads(_state(db, "early_records") or '[null,0]')
    return count if day == str(today) else 0


def _guard_account(db, observed):
    recorded = _state(db, "account_id")
    if account_state(recorded, observed) == "mismatch":
        raise _Mismatch


def _series_payload(doc, collection, moment, value):
    text = doc.get("source") if collection == "heartrate" else (
        "charging" if doc.get("charging") is True else "in_charger" if doc.get("in_charger") is True else "")
    return {"collection": collection, "ts_us": timestamp_us(moment), "value": float(value),
            "value_text": text if isinstance(text, str) else None}


def _fold(collection, records, today, check_time):
    folded, skipped = {}, []
    for doc in records:
        check_time()
        day = None
        try:
            if not isinstance(doc, dict):
                raise ValueError
            if collection in SERIES:
                kind, field = SERIES[collection]
                moment, value = oura._localized(doc, ("timestamp",)), oura._numeric(doc.get(field))
                day = moment.date() if moment else None
                if moment is None or value is None:
                    raise ValueError
                key = (_key(["oura", kind, doc["timestamp"]]),)
                data = _series_payload(doc, collection, moment, value)
                raw = oura._json(data)
                size = len(oura._json(doc).encode())
            else:
                ident = doc.get("id")
                day = oura._day(doc)
                if not isinstance(ident, str) or not ident:
                    raise ValueError
                if day and day > today:
                    continue
                raw = oura._json(doc)
                size = len(raw.encode())
                key = (collection, ident)
                data = {"day": day.isoformat() if day else None, "record_json": raw}
            if size > oura.MAX_DOCUMENT:
                raise ValueError
            folded[key] = (data, raw, day)
        except (ValueError, RecursionError, OverflowError):
            skipped.append(day)
    return folded, skipped


def _write_row(db, table, keys, values, **insert_only):
    columns = {**keys, **values, **insert_only}
    updates = ", ".join(f"{name}=excluded.{name}" for name in values)
    db.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
               f"ON CONFLICT ({','.join(keys)}) DO UPDATE SET {updates}", tuple(columns.values()))


def _store(db, kind, key, values, raw, observed, old_owner):
    table = "oura_ext_" + kind
    where = " AND ".join(f"{name}=?" for name in key)
    params = tuple(key.values())
    old = db.execute(f"SELECT * FROM {table} WHERE {where}", params).fetchone()
    if old is None:
        old_sha = None
    elif kind == "document":
        old_sha = old["content_sha"]
    else:
        old_sha = _sha(oura._json({column: old[column] for column in values}))
    sha = _sha(raw)
    conflict_key = {"kind": kind, "key": "/".join(params), "account_id": observed}
    if old and old_sha != sha:
        if observed is None:
            changed = old["conflict_sha"] != sha
            if changed:
                db.execute(f"UPDATE {table} SET conflict_sha=? WHERE {where}", (sha, *params))
            return "unverified_deferred", changed
        if old["account_id"] != observed and not (
                old["account_id"] is None and old["origin"] == "v060" and old_owner == observed):
            version = db.execute("SELECT content_sha FROM oura_ext_conflict WHERE kind=? AND key=? AND account_id=?",
                                 tuple(conflict_key.values())).fetchone()
            changed = not version or version[0] != sha
            if changed:
                _write_row(db, "oura_ext_conflict", conflict_key,
                           {"record_json": raw, "content_sha": sha, "seq": _next_seq(db)})
            return "conflict_deferred", changed
    if old_sha != sha:
        if kind == "document":
            values = {**values, "content_sha": sha}
        seq = _next_seq(db)
        insert_only = {"first_seq": seq} if kind == "series" else {}
        _write_row(db, table, key, {**values, "seq": seq, "account_id": observed, "conflict_sha": None},
                   **insert_only)
    elif observed is not None and old["account_id"] is None:
        db.execute(f"UPDATE {table} SET account_id=? WHERE {where}", (observed, *params))
    if observed is not None:
        db.execute("DELETE FROM oura_ext_conflict WHERE kind=? AND key=? AND account_id=?",
                   tuple(conflict_key.values()))
    return None, False


def _update_holds(db, collection, first, last, held_days):
    previous = _held(db, collection)
    prior = [(date.fromisoformat(a), date.fromisoformat(b)) for a, b in previous]
    if held_days:
        # A known conflict returned in padding is already covered by its own hold.
        if all(day is not None and not first <= day <= last and any(a <= day <= b for a, b in prior)
               for day in held_days):
            return
        limit = (9 if collection in SERIES else 92) * DAY
        spans = [*prior, (first, last)]
        for day in {day for day in held_days if day is not None and not first <= day <= last}:
            if first - DAY <= day <= last + DAY and last - first + DAY < limit:
                # Connect a padding day to the request that found it.
                spans.append((min(first, day), max(last, day)))
            else:
                spans.append((day, day))
        remaining = []
        for a, b in sorted(spans):
            if remaining and a <= remaining[-1][1] and max(b, remaining[-1][1]) - remaining[-1][0] < limit:
                low, high = remaining[-1]
                remaining[-1] = (low, max(b, high))
            else:
                remaining.append((a, b))
    else:
        remaining = [span for a, b in prior for span in
                     ((a, min(b, first - DAY)), (max(a, last + DAY), b)) if span[0] <= span[1]]
    remaining = [list(span) for span in sorted({(str(a), str(b)) for a, b in remaining})]
    if remaining != previous:
        _set(db, "held:" + collection, oura._json(remaining))


def _publish(path, collection, folded, observed, first, last, replay, failed, skipped, result, check_time, initial,
             floor):
    kind = "series" if collection in SERIES else "document"
    columns = ("dedupe_key",) if kind == "series" else ("collection", "document_id")
    kept, deferred, held_days = 0, set(), list(skipped)
    with closing(connect(path)) as db, write_txn(db):
        check_time()
        _guard_account(db, observed)
        if folded and observed is not None:
            _set(db, "account_id", observed)
        old_owner = _state(db, "v060_account_id")
        for key, (values, raw, day) in folded.items():
            check_time()
            reason, changed = _store(db, kind, dict(zip(columns, key)), values, raw, observed, old_owner)
            kept += changed
            if reason:
                deferred.add(reason)
                held_days.append(day)
        if first is not None:
            name = "frontier:" + collection
            stored = _state(db, name)
            if replay:
                cursor = "held_cursor:" + collection
                _set(db, cursor, int(_state(db, cursor) or 0) + 1)
            if failed:
                if not replay and stored is not None:
                    _set(db, name, min(date.fromisoformat(stored), first))
            else:
                frontier = date.fromisoformat(stored or initial)
                _set(db, name, frontier)
                if not replay:
                    frontier = max(frontier, floor)
                if first <= frontier <= last + DAY:
                    _set(db, name, last + DAY)
                _update_holds(db, collection, first, last, held_days)
            unfinished = _unfinished(db, collection)
    if first is not None and unfinished is not None:
        result["first_unfinished"][collection] = unfinished
    result["kept_conflicts"] += kept
    for reason in deferred:
        result[reason] += 1
    return "failed" if failed else "held" if held_days else "ok"


def _windows(path, collection, first, today):
    if first is None:
        yield None, None, False
        return
    with read_samples(path) as db:
        previous = _held(db, collection)
    requested = []
    while first <= today:
        last = min(today, first + (6 if collection in SERIES else 89) * DAY)
        requested.append((first.isoformat(), last.isoformat()))
        yield first, last, False
        first = last + DAY
    with read_samples(path) as db:
        remaining = [(a, b) for a, b in _held(db, collection) if any(low <= a <= b <= high for low, high in previous)
                     and not any(low <= a <= b <= high for low, high in requested)]
        cursor = int(_state(db, "held_cursor:" + collection) or 0)
    if remaining:
        start = cursor % len(remaining)
        for first, last in (remaining[start:] + remaining[:start])[:16]:
            yield date.fromisoformat(first), date.fromisoformat(last), True


def _verify(client, access):
    try:
        record = client.page("personal_info", access, {})
    except _TRANSPORT_ERRORS:
        return None, None
    record.pop("email", None)
    ident = record.get("id")
    return (ident if isinstance(ident, str) else None), record


def check_account(recorded, token_provider):
    """None to go on, "mismatch" for another account than the stored one, "unverified" when Oura gave no answer,
    or the connection's own message."""
    if recorded is None:
        return None
    client = ExtensionClient(samples_path().parent)
    client.deadline = time.monotonic() + 30  # the caller is waiting
    try:
        try:
            access = client.credential()
        except _Deferred:
            access = token_provider()  # expired since the last sync: refresh it, as the core sync would
        observed = client.page("personal_info", access, {}).get("id")
    except HTTPError as exc:
        # Without the personal permission nothing can be compared. The core sync reports a rejected token.
        return "unverified" if exc.code == 429 or exc.code >= 500 else None
    except (oura_auth.OuraReconnect, oura_auth.OuraCredentialsError):
        return None  # the core sync reports a lost connection
    except oura_auth.OuraAuthError as exc:
        return str(exc)
    except (_Deadline, *_TRANSPORT_ERRORS):
        return "unverified"
    state = account_state(recorded, observed if isinstance(observed, str) else None)
    return None if state == "verified" else state


def _asked(scopes):
    return ("personal_info", *(name for name, scope in SCOPES.items()
                               if name != "personal_info" and (not scopes or scope in scopes)))


def _run_windows(path, client, today, scopes, backfill, result):
    access = client.credential()
    observed, person = _verify(client, access)
    initial = str(today - (backfill - 1) * DAY)
    floor = today - 3650 * DAY
    for collection in _asked(scopes):
        name = "frontier:" + collection
        first = None
        if collection not in UNDATED:
            with read_samples(path) as db:
                _guard_account(db, observed)
                prior = _state(db, name)
            # These are asked for by the day they began, and their end can come weeks later.
            again = 61 if collection in ("rest_mode_period", "enhanced_tag") else 6
            first = max(floor, min(date.fromisoformat(prior or initial), today - again * DAY))
        # After a longer gap, the ring can have uploaded readings from before the frontier. Only the request starts
        # earlier, so failed passes do not move the frontier back.
        resumed = prior if collection == "heartrate" else None
        result["collections"][collection] = "ok"
        for first, last, replay in _windows(path, collection, first, today):
            try:
                for _ in range(2):
                    current = client.credential()
                    if current != access:
                        access = current
                        observed, person = _verify(client, access)
                    if first is not None and prior is None and client.credential() == access:
                        with closing(connect(path)) as db, write_txn(db):
                            _guard_account(db, observed)
                            if _state(db, name) is None:
                                _set(db, name, initial)
                        prior = initial
                    records, failed = [], False
                    try:
                        if collection == "personal_info":
                            records, failed = ([person], False) if person is not None else ([], True)
                        else:
                            client.list(collection, first - 2 * DAY if str(first) == resumed else first, last, access,
                                        records)
                    except _TRANSPORT_ERRORS:
                        failed = True
                    if client.credential() == access:
                        break
                else:
                    records, failed = [], True
                folded, skipped = _fold(collection, records if not failed else (), today, client.check_time)
                state = _publish(path, collection, folded, observed, first, last, replay, failed, skipped,
                                 result, client.check_time, initial, floor)
                result["skipped"] += len(skipped)
            except (_Deadline, _Deferred):
                result["collections"][collection] = "failed"
                if first is not None:
                    # The failed window writes no records. Its account guard still applies.
                    _publish(path, collection, {}, observed, first, last, replay, True, (),
                             result, lambda: None, initial, floor)
                raise
            if state != "ok":
                result["collections"][collection] = state
                result["status"] = "failed"
                if len(result["warnings"]) < 10:
                    result["warnings"].append(f"{collection}: window incomplete; will retry.")
            if state == "failed":
                break


def run_pass(path, scopes, backfill, today, *, opener=None):
    client = ExtensionClient(path.parent, opener=opener)
    result = {"status": "ok", "collections": {}, "first_unfinished": {}, "skipped": 0, "kept_conflicts": 0,
              "unverified_deferred": 0, "conflict_deferred": 0, "warnings": []}
    try:
        with read_samples(path) as db:
            ready = copy_checked(db)
    except sqlite3.DatabaseError:
        ready = False
    try:
        if ready:
            _run_windows(path, client, today, scopes, backfill, result)
        else:
            result["status"] = "deferred"
            result["warnings"].append("Waiting for the 0.6.0 copy check.")
    except (_Mismatch, _Deferred, _Deadline) as exc:
        status, reason = {
            _Mismatch: ("held", "The verified account differs from the stored account."),
            _Deferred: ("deferred", "No usable connection with more than 300 seconds remaining."),
            _Deadline: ("failed", "The extension reached its time limit."),
        }[type(exc)]
        result["status"] = status
        result["warnings"] = [*result["warnings"][:9], reason]
        if not isinstance(exc, _Mismatch):
            result["collections"] = {**dict.fromkeys(_asked(scopes), "failed"), **result["collections"]}
    except Exception:
        result["status"] = "failed"
        result["warnings"] = [*result["warnings"][:9], "The extension pass could not finish."]
    result["date"] = _now().isoformat()
    try:
        if path.is_file():
            with closing(connect(path)) as db, write_txn(db):
                _set(db, "last_pass", oura._json(result))
    except sqlite3.Error:
        if ready and result["status"] != "held":
            raise
        _LOG.warning("Oura extension could not record its last pass.")
    _LOG.info("Oura extension %s: kept_conflicts=%d unverified_deferred=%d conflict_deferred=%d",
              result["status"], result["kept_conflicts"], result["unverified_deferred"], result["conflict_deferred"])
    return result


def start_extension(frozen_status, scopes, backfill, today):
    if frozen_status != "cancelled":
        try:
            path = samples_path().resolve()
            with jobs._LOCK:
                origin = jobs._ACTIVE.get(oura.PARSER.replace("_", "-"))
            if origin is not current_thread():
                origin = None

            def after_frozen():
                if origin is not None:
                    origin.join()
                return run_pass(path, scopes, backfill, today)

            jobs.submit(JOB, after_frozen, wait_s=0)
        except Exception:
            _LOG.warning("Oura extension could not start.")


def _legacy_docs(db):
    marks = ",".join("?" for _ in DOCUMENTS)
    return db.execute("SELECT collection,document_id,day,record_json FROM oura_document "
                      f"WHERE collection IN ({marks}) ORDER BY fetched_at,id", DOCUMENTS)


def _legacy_series(db, order):
    names = {kind: name for name, (kind, _) in SERIES.items()}
    for key, kind, when, value, text in db.execute(
        "SELECT dedupe_key,type,start_utc,value,value_text FROM sample WHERE provider='oura' "
        f"AND type IN (?,?) ORDER BY {order}", tuple(names),
    ):
        yield key, names[kind], timestamp_us(_date(when)), value, text


def _verify_copy(db, documents):
    for collection, ident, day, raw in documents:
        saved = db.execute("SELECT day,record_json FROM oura_ext_document WHERE collection=? AND document_id=?",
                           (collection, ident)).fetchone()
        if saved is None or tuple(saved) != (day, raw):
            raise ValueError("Document copies differ.")
    saved = db.execute("SELECT e.dedupe_key,e.collection,e.ts_us,e.value,e.value_text FROM oura_ext_series e "
                       "JOIN sample s USING(dedupe_key) WHERE s.provider='oura' AND s.type IN (?,?) ORDER BY e.dedupe_key",
                       tuple(kind for kind, _ in SERIES.values()))
    for row, expected in zip(saved, _legacy_series(db, "dedupe_key"), strict=True):
        if tuple(row) != expected:
            raise ValueError("Series copies differ.")


def copy_v060(db):
    """Copy the old raw rows atomically. An unreadable source leaves its original in place."""
    marker, error = _COPY_MARKERS
    try:
        if copy_checked(db):
            return
        try:
            with write_txn(db):
                if copy_checked(db):
                    return
                documents = list(_legacy_docs(db))
                seq = int(_state(db, "seq") or 0)
                # Overlap stamps commit only if the copy verification below succeeds.
                for collection, ident, day, raw in documents:
                    if db.execute("INSERT INTO oura_ext_document VALUES (?,?,?,?,?,?,NULL,'v060',NULL) "
                                  "ON CONFLICT(collection,document_id) DO NOTHING",
                                  (collection, ident, day, raw, _sha(raw), seq + 1)).rowcount:
                        seq += 1
                    else:
                        db.execute("UPDATE oura_ext_document SET origin='v060' WHERE collection=? AND document_id=? "
                                   "AND account_id IS NULL AND origin IS NOT 'v060'", (collection, ident))
                for key, collection, when, value, text in _legacy_series(db, "id"):
                    if db.execute("INSERT INTO oura_ext_series VALUES (?,?,?,?,?,?,NULL,'v060',NULL,?) "
                                  "ON CONFLICT(dedupe_key) DO NOTHING",
                                  (key, collection, when, value, text, seq + 1, seq + 1)).rowcount:
                        seq += 1
                    else:
                        db.execute("UPDATE oura_ext_series SET origin='v060' WHERE dedupe_key=? "
                                   "AND account_id IS NULL AND origin IS NOT 'v060'", (key,))
                _verify_copy(db, documents)
                if seq:
                    _set(db, "seq", seq)
                people = [json.loads(row[3]) for row in documents if row[0] == "personal_info"]
                if len(people) == 1 and isinstance(people[0], dict) and isinstance(people[0].get("id"), str):
                    _set(db, "v060_account_id", people[0]["id"])
                _set(db, marker, 1)
        except (ValueError, _EntryError, OverflowError, TypeError, RecursionError, UnicodeError):
            with write_txn(db):
                if not _state(db, marker):
                    _set(db, error, 1)
    except sqlite3.Error:
        pass
