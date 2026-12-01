"""Seeded offline Oura sync sequences and replay oracle."""
import json
import os
import random
from contextlib import closing, ExitStack
from datetime import date, datetime, timedelta
from io import BytesIO
from threading import Event
from urllib.error import HTTPError
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

SEED = 6102
# The two extra seeds delete a session and a workout during partial reads.
SEEDS = (*range(SEED, SEED + 64), 6170, 6296)
TODAY = date(2024, 3, 10)
BACKFILL = 93
DAYS = tuple((TODAY - timedelta(days=offset)).isoformat() for offset in (92, 4, 3, 2, 1, 0))
PROFILE = {"id": "account-a"}
B_SCORE = 19
DAILY = {"daily_activity": "activity_score", "daily_readiness": "readiness_score"}
COLLECTIONS = (*DAILY, "sleep", "session", "workout")
UNVERIFIED_PATHS = ("no-scope", "403", "refresh")
READS = (("complete", "partial", "cancelled") +
         tuple(f"{path}-{reply}" for path in UNVERIFIED_PATHS for reply in ("empty", "b")))
OPERATIONS = ("add", "revise", "move", "omit", "double", "reissue")
EVENTS = ("session", "workout")
TABLES = ("oura_document", "sample", "daily_rollup", "oura_heart_rate_range", "oura_cursor")
OFFSETS = {
    "utc": ("+00:00",),
    "plus2": ("+02:00",),
    "minus5": ("-05:00",),
    "plus9": ("+09:00",),
    "travel": ("+02:00", "-05:00", "+09:00"),
    "dst": ("+02:00", "+01:00"),
}


def record(collection, ident, day, value):
    fields = {"id": ident, "day": day}
    if collection == "daily_activity":
        return {**fields, "score": value, "steps": value * 100, "active_calories": value * 2}
    if collection == "daily_readiness":
        return {**fields, "score": value, "temperature_deviation": value / 100}
    if collection == "sleep":
        start = f"{day}T03:00:00Z"
        return {**fields, "type": "long_sleep", "bedtime_start": start, "total_sleep_duration": value * 60,
                "average_hrv": value, "hrv": {"interval": 300, "timestamp": start, "items": [value]}}
    start = datetime.fromisoformat(f"{day}T10:00:00+00:00")
    duration = timedelta(seconds=30) if ident.startswith("b-") else timedelta(minutes=value)
    return {**fields, "start_datetime": start.isoformat(), "end_datetime": (start + duration).isoformat(),
            "calories": value, "distance": value * 10}


def shared_bounds_sequence(revise_readiness):
    """A returned readiness record reads the offset of a deferred sleep revision."""
    day = DAYS[-2]
    original = record("sleep", "night", day, 60)
    revised = record("sleep", "night", day, 75)
    for doc, offset in ((original, "+02:00"), (revised, "-05:00")):
        stamp = doc["bedtime_start"].removesuffix("Z") + offset
        doc["bedtime_start"] = doc["hrv"]["timestamp"] = stamp
    ready = record("daily_readiness", "readiness", day, 62)
    returned = record("daily_readiness", "readiness", day, 75) if revise_readiness else ready
    initial = {"sleep": [original], "daily_readiness": [ready]}
    partial = {"sleep": [revised], "daily_readiness": [returned]}
    final = {"sleep": [revised], "daily_readiness": []}
    return {"initial": initial, "steps": [{"kind": "partial", "partial": "sleep", "records": partial}],
            "retries": [partial], "final": final}


def seeded_sequence(seed, offset_mode="utc"):
    rng = random.Random(seed)
    stream = {}
    for coll in COLLECTIONS:
        stream[coll] = {}
        for index, day in enumerate((DAYS[0], DAYS[2], DAYS[-2])):
            ident = f"a-{coll}-start-{index}"
            stream[coll][ident] = record(coll, ident, day, 60 + index)
    initial = {coll: list(pool.values()) for coll, pool in stream.items()}
    steps, retries = [], []
    for index in range(rng.randint(2, 4)):
        kind = rng.choice(READS)
        step = {"kind": kind, "operations": {}, "records": {}}
        for coll, pool in stream.items():
            operations = OPERATIONS + ("delete",) if coll in EVENTS else OPERATIONS
            operation = rng.choice(operations) if pool else "add"
            ident = rng.choice(tuple(pool)) if pool else None
            day = rng.choice(DAYS)
            if operation in ("add", "double"):
                for sibling in range(2 if operation == "double" else 1):
                    new_id = f"a-{coll}-{index}-{sibling}"
                    pool[new_id] = record(coll, new_id, day, rng.randint(40, 99))
            elif operation in ("revise", "move"):
                old_day = pool[ident]["day"]
                day = rng.choice([d for d in DAYS if d != old_day]) if operation == "move" else old_day
                pool[ident] = record(coll, ident, day, rng.randint(40, 99))
            elif operation == "reissue":
                old_day = pool.pop(ident)["day"]
                new_id = f"a-{coll}-{index}-reissued"
                pool[new_id] = record(coll, new_id, old_day, rng.randint(40, 99))
            elif operation == "delete":
                del pool[ident]
            step["operations"][coll] = (operation, ident)
            step["records"][coll] = [doc for key, doc in pool.items() if operation != "omit" or key != ident]
            if coll in DAILY and index % 2:
                # Oura can return unchanged IDs in a different order on a later read.
                step["records"][coll].reverse()
        if kind == "partial":
            step["partial"] = rng.choice(COLLECTIONS)
        elif kind == "cancelled":
            step["cancel_after"] = rng.choice(COLLECTIONS)
        elif kind != "complete":
            path, reply_kind = kind.rsplit("-", 1)
            step["unverified"] = path
            step["records"] = {coll: ([record(coll, f"b-{coll}-{index}", rng.choice(DAYS), B_SCORE)]
                                      if reply_kind == "b" else []) for coll in COLLECTIONS}
        steps.append(step)
        retries.append({coll: list(pool.values()) for coll, pool in stream.items()})
    versions = {}

    def shift_sleep(records, offset):
        periods = []
        for doc in records.get("sleep", []):
            accepted = versions.setdefault(json.dumps(doc, sort_keys=True), offset)
            stamp = doc["bedtime_start"].removesuffix("Z") + accepted
            periods.append({**doc, "bedtime_start": stamp, "hrv": {**doc["hrv"], "timestamp": stamp}})
        return {**records, "sleep": periods}

    offsets = OFFSETS[offset_mode]
    if offset_mode != "utc":
        initial = shift_sleep(initial, offsets[0])
        for index, (step, retry) in enumerate(zip(steps, retries, strict=True), 1):
            offset = offsets[min(index, len(offsets) - 1)]
            step["records"] = shift_sleep(step["records"], offset)
            retries[index - 1] = shift_sleep(retry, offset)
    return {"initial": initial, "steps": steps, "retries": retries, "final": retries[-1]}


def sequence_reads(sequence):
    initial = {"kind": "complete", "records": sequence["initial"], "initial": True}
    final = {"kind": "complete", "records": sequence["final"]}
    return [initial, *sequence["steps"], final]


def run_step(samples, vault, step, *, established, inclusive, legacy_scopes_only=False, trace=None):
    from caduceus.core import sources
    from caduceus.health import oura

    unverified = step.get("unverified")
    scopes = ["daily", "workout"]
    if not legacy_scopes_only:
        # Introduce session after setup to exercise held reads with no existing cursor.
        if not step.get("initial"):
            scopes.append("session")
        if unverified != "no-scope" and (established or unverified):
            scopes.append("personal")
    profile = PROFILE if established else {"id": ""}
    cancel = Event()
    read = []
    partial = step.get("partial")
    cancel_after = step.get("cancel_after")
    if legacy_scopes_only:
        # v0.5.1 exposed workout but had no session endpoint.
        partial = "workout" if partial == "session" else partial
        cancel_after = "workout" if cancel_after == "session" else cancel_after

    def opener(request, **_):
        url = urlsplit(request.full_url)
        collection = url.path.rsplit("/", 1)[-1]
        if collection == "personal_info":
            if unverified == "403":
                raise HTTPError(request.full_url, 403, "synthetic", {}, None)
            body = profile
        else:
            if unverified == "refresh" and request.get_header("Authorization") == "Bearer initial":
                raise HTTPError(request.full_url, 401, "synthetic", {}, None)
            bounds = parse_qs(url.query)
            first, end = bounds["start_date"][0], bounds["end_date"][0]
            docs = [doc for doc in step["records"].get(collection, [])
                    if first <= doc["day"] and (doc["day"] <= end if inclusive else doc["day"] < end)]
            read.append({"collection": collection, "first": first, "end": end, "records": docs,
                         "partial": partial == collection})
            body = {"data": docs + ([{"day": first}] if partial == collection else [])}
        return BytesIO(json.dumps(body).encode())

    def access(*, rejected=None):
        return "reconnected" if rejected else "initial"

    # Both versions report progress after committing the window, including their last window.
    update = sources.update_progress

    def progress(*args, **kwargs):
        update(*args, **kwargs)
        if cancel_after and read and read[-1]["collection"] == cancel_after:
            cancel.set()

    client = oura.OuraClient(access, opener=opener)
    today = step.get("today", TODAY + timedelta(days=1) if established and unverified else TODAY)
    with patch.object(sources, "update_progress", progress):
        result = oura.sync_oura(client, samples, vault, backfill_days=BACKFILL, today=today, scopes=scopes, cancel=cancel)
    assert result.status == ("cancelled" if cancel_after else "succeeded"), result.as_dict()
    if partial:
        assert result.counts["documents_skipped"] == sum(w["partial"] for w in read) > 0
    if established and unverified:
        assert result.warnings.count(oura._ACCOUNT_HELD) == 1
    if step.get("initial"):
        assert len([w for w in read if w["collection"] == "daily_activity"]) > 1
    if trace is not None:
        trace.extend(read)
    return result


def table_rows(samples, table, *, predicate="", ignore=()):
    rows = samples.execute(f"SELECT * FROM {table} {predicate}")
    keep = [index for index, column in enumerate(rows.description) if column[0] not in ignore]
    return sorted((tuple(row[index] for index in keep) for row in rows), key=repr)


def oracle_state(samples):
    ignore = ("id", "fetched_at", "updated_at")
    tables = {table: table_rows(samples, table, ignore=ignore) for table in TABLES}
    tables["settings"] = table_rows(samples, "settings", ignore=ignore,
                                    predicate="WHERE key GLOB 'oura_*' OR key GLOB 'migration:oura_*'")
    if samples.execute("SELECT 1 FROM sqlite_schema WHERE name='oura_observation'").fetchone():
        tables["oura_observation"] = table_rows(samples, "oura_observation")
    return tables


def assert_no_b_data(samples):
    assert not samples.execute("SELECT 1 FROM oura_document WHERE document_id GLOB 'b-*' "
                               "OR json_extract(record_json,'$.score')=?", (B_SCORE,)).fetchone()
    for coll, metric in DAILY.items():
        assert not samples.execute("SELECT 1 FROM sample WHERE type=? AND value=?", ("oura:" + metric, B_SCORE)).fetchone()
        assert not samples.execute("SELECT 1 FROM daily_rollup WHERE metric=? AND value=?", (metric, B_SCORE)).fetchone()
    assert not samples.execute("SELECT 1 FROM daily_rollup WHERE metric='hrv_rmssd_sleep' AND value=?", (B_SCORE,)).fetchone()
    assert not samples.execute("SELECT 1 FROM daily_rollup WHERE metric IN ('session_minutes','workout_minutes') "
                               "AND value<>CAST(value AS INTEGER)").fetchone()


def shown_scores(scores):
    shown = {metric: {} for metric in DAILY.values()}
    start, last = date.fromisoformat(DAYS[0]), date.fromisoformat(DAYS[-1])
    while start <= last:
        end = min(last, start + timedelta(days=30))
        days = json.loads(scores({"op": "scores", "from": start.isoformat(), "to": end.isoformat()}))["days"]
        for day in days:
            for collection, metric in DAILY.items():
                if collection in day:
                    shown[metric][day["day"]] = day[collection]["score"]
        start = end + timedelta(days=1)
    return shown


def assert_scores_match(samples, scores):
    for metric, expected in shown_scores(scores).items():
        assert dict(samples.execute("SELECT day,value FROM daily_rollup WHERE metric=?", (metric,))) == expected


def document_rows(samples, coll):
    return {row["document_id"]: row for row in samples.execute("SELECT * FROM oura_document WHERE collection=?", (coll,))}


def copy_and_retry(samples, vault, retry, inclusive):
    from caduceus.core.db import connect

    with closing(connect(":memory:")) as s, closing(connect(":memory:")) as v:
        samples.backup(s)
        vault.backup(v)
        run_step(s, v, retry, established=True, inclusive=inclusive)
        return oracle_state(s)


def pytest_generate_tests(metafunc):
    metafunc.parametrize("seed", SEEDS)
    metafunc.parametrize("established", [True, False], ids=["established", "no-account"])
    metafunc.parametrize("inclusive", [True, False], ids=["inclusive", "exclusive"])
    modes = os.environ.get("CADUCEUS_OURA_OFFSETS", "utc,travel,dst").split(",")
    metafunc.parametrize("offset_mode", modes)


def test_seeded_oura_sequences(samples, vault, fake_ctx, seed, established, inclusive, offset_mode):
    from caduceus.core.db import open_samples, open_vault
    from caduceus.health import oura
    from caduceus.tools import make_handler

    sequence = seeded_sequence(seed, offset_mode)
    scores = make_handler("caduceus_trend", fake_ctx)
    keys = set()
    with ExitStack() as stack:
        if established:
            oracle_samples = stack.enter_context(closing(open_samples(":memory:")))
            oracle_vault = stack.enter_context(closing(open_vault(":memory:")))
        for index, step in enumerate(sequence_reads(sequence)):
            try:
                unverified = step.get("unverified")
                if established and unverified:
                    before = oracle_state(samples)
                partial = step.get("partial")
                if partial:
                    prior = document_rows(samples, partial)
                    if partial in DAILY:
                        kinds = oura._daily_kinds(partial)
                        prior_samples = [r for r in samples.execute("SELECT * FROM sample ORDER BY id") if r["type"] in kinds]
                windows = []
                run_step(samples, vault, step, established=established, inclusive=inclusive, trace=windows)
                if partial:
                    additions = {doc["id"]: doc for w in windows if w["collection"] == partial for doc in w["records"]
                                 if doc["id"] not in prior}
                    rows = document_rows(samples, partial)
                    assert prior.items() <= rows.items()
                    assert {ident: json.loads(row["record_json"]) for ident, row in rows.items() if ident not in prior} == additions
                    if partial in DAILY:
                        days = {doc["day"] for doc in additions.values()}
                        assert [r for r in samples.execute("SELECT * FROM sample ORDER BY id")
                                if r["type"] in kinds and r["local_day"] not in days] == [
                                    r for r in prior_samples if r["local_day"] not in days]
                if established:
                    assert_no_b_data(samples)  # (i)
                else:
                    assert not samples.execute("SELECT 1 FROM settings WHERE key='oura_account_id'").fetchone()
                assert_scores_match(samples, scores)  # (ii)
                if established and unverified:
                    assert before == oracle_state(samples)  # (iii), including cursors and markers
                current = {tuple(r) for r in samples.execute("SELECT collection,document_id,id FROM oura_document")}
                assert keys <= current  # (iv)
                keys = current
                if established:
                    if not unverified:
                        run_step(oracle_samples, oracle_vault, step, established=True, inclusive=inclusive)
                    if 1 <= index <= len(sequence["steps"]):
                        retry = {"kind": "complete", "records": sequence["retries"][index - 1]}
                        assert copy_and_retry(samples, vault, retry, inclusive) == copy_and_retry(
                            oracle_samples, oracle_vault, retry, inclusive)  # (v) for this prefix
                    else:
                        assert oracle_state(samples) == oracle_state(oracle_samples)
            except AssertionError as exc:
                exc.add_note(f"seed={seed}, inclusive={inclusive}, established={established}, offset={offset_mode}, step={index}, "
                             f"sequence={sequence['steps']!r}")
                raise
