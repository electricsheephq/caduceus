"""Seeded offline Oura sync sequences and replay oracle."""
import json
import random
from contextlib import closing
from datetime import date, timedelta
from io import BytesIO
from threading import Event
from urllib.error import HTTPError
from urllib.parse import urlsplit

SEED = 6102
SEED_COUNT = 64
SEEDS = range(SEED, SEED + SEED_COUNT)
TODAY = date(2024, 3, 10)
DAYS = tuple((TODAY - timedelta(days=offset)).isoformat() for offset in (2, 1, 0))
PROFILE = {"id": "account-a"}
B_SCORE = 19
UNVERIFIED_PATHS = ("no-scope", "403", "refresh")
READS = (("complete", "partial", "cancelled") +
         tuple(f"{path}-{reply}" for path in UNVERIFIED_PATHS for reply in ("empty", "b")))
OPERATIONS = ("add", "revise", "move", "omit", "double")
TABLES = ("oura_document", "sample", "daily_rollup", "oura_heart_rate_range", "oura_cursor")


def activity(ident, day, score):
    return {"id": ident, "day": day, "score": score, "steps": score * 100, "active_calories": score * 2}


def seeded_sequence(seed):
    rng = random.Random(seed)
    stream = {f"a-start-{index}": activity(f"a-start-{index}", day, 60 + index)
              for index, day in enumerate(DAYS[:2])}
    initial = list(stream.values())
    steps = []
    for index in range(rng.randint(2, 4)):
        kind, operation = rng.choice(READS), rng.choice(OPERATIONS)
        ident = rng.choice(tuple(stream))
        day = rng.choice(DAYS)
        if operation in ("add", "double"):
            for sibling in range(2 if operation == "double" else 1):
                new_id = f"a-{index}-{sibling}"
                stream[new_id] = activity(new_id, day, rng.randint(40, 99))
        elif operation == "revise":
            score = 40 + (stream[ident]["score"] - 39) % 60
            stream[ident] = activity(ident, stream[ident]["day"], score)
        elif operation == "move":
            new_day = rng.choice([day for day in DAYS if day != stream[ident]["day"]])
            stream[ident] = {**stream[ident], "day": new_day}

        records = [record for key, record in stream.items() if operation != "omit" or key != ident]
        step = {"kind": kind, "operation": operation, "target": ident}
        if kind == "partial":
            records.append({})
        elif kind not in ("complete", "cancelled"):
            path, reply_kind = kind.rsplit("-", 1)
            step["unverified"] = path
            records = [activity(f"b-{index}", day, B_SCORE)] if reply_kind == "b" else []
        steps.append({**step, "records": records})
    return {"initial": initial, "steps": steps, "final": list(stream.values())}


def run_step(samples, vault, step, *, established, legacy_scopes_only=False):
    # Import from whichever source tree the caller is exercising.
    from caduceus.health import oura

    unverified = step.get("unverified")
    scopes = ["daily", "workout"]
    if not legacy_scopes_only and unverified != "no-scope" and (established or unverified):
        scopes.append("personal")
    # A vault without an established account can see a refresh, but never a successful profile check.
    profile = PROFILE if established else {"id": ""}
    cancel = Event()
    activity_read = False

    def opener(request, **_):
        nonlocal activity_read
        collection = urlsplit(request.full_url).path.rsplit("/", 1)[-1]
        if collection == "personal_info":
            if unverified == "403":
                raise HTTPError(request.full_url, 403, "synthetic", {}, None)
            body = profile
        else:
            if unverified == "refresh" and request.get_header("Authorization") == "Bearer initial":
                raise HTTPError(request.full_url, 401, "synthetic", {}, None)
            if step["kind"] == "cancelled" and activity_read and collection != "daily_activity":
                cancel.set()
            if collection == "daily_activity":
                activity_read = True
            body = {"data": step["records"] if collection == "daily_activity" else []}
        return BytesIO(json.dumps(body).encode())

    def access(*, rejected=None):
        return "reconnected" if rejected else "initial"

    client = oura.OuraClient(access, opener=opener)
    today = TODAY + timedelta(days=1) if established and unverified else TODAY
    result = oura.sync_oura(client, samples, vault, backfill_days=3, today=today, scopes=scopes, cancel=cancel)
    assert result.status == ("cancelled" if step["kind"] == "cancelled" else "succeeded"), result.as_dict()
    if step["kind"] == "partial":
        assert result.counts["documents_skipped"] == 1
    if established and unverified:
        assert result.warnings.count(oura._ACCOUNT_HELD) == 1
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
    return tables


def assert_no_b_data(samples):
    assert not samples.execute("SELECT 1 FROM oura_document WHERE document_id GLOB 'b-*' "
                               "OR json_extract(record_json,'$.score')=?", (B_SCORE,)).fetchone()
    assert not samples.execute("SELECT 1 FROM sample WHERE value IN (?,?,?)",
                               (B_SCORE, B_SCORE * 100, B_SCORE * 2)).fetchone()
    assert not samples.execute("SELECT 1 FROM daily_rollup WHERE value IN (?,?,?)",
                               (B_SCORE, B_SCORE * 100, B_SCORE * 2)).fetchone()


def assert_scores_match(samples, scores):
    published = dict(samples.execute("SELECT day,value FROM daily_rollup WHERE metric='activity_score'"))
    shown = json.loads(scores({"op": "scores", "from": DAYS[0], "to": DAYS[-1]}))["days"]
    assert published == {day["day"]: day["daily_activity"]["score"] for day in shown}


def activity_records(samples):
    return {row["document_id"]: row for row in samples.execute("SELECT * FROM oura_document WHERE collection='daily_activity'")}


def samples_outside(samples, days):
    return [tuple(row) for row in samples.execute("SELECT * FROM sample ORDER BY id") if row["local_day"] not in days]


def pytest_generate_tests(metafunc):
    metafunc.parametrize("seed", SEEDS)
    metafunc.parametrize("established", [True, False], ids=["established", "no-account"])


def test_seeded_oura_sequences(samples, vault, fake_ctx, tmp_path, seed, established):
    from caduceus.core.db import open_samples, open_vault
    from caduceus.tools import make_handler

    sequence = seeded_sequence(seed)
    initial = {"kind": "complete", "records": sequence["initial"]}
    final = {"kind": "complete", "records": sequence["final"]}
    scores = make_handler("caduceus_trend", fake_ctx)
    keys_sql = "SELECT collection,document_id,id FROM oura_document"

    try:
        run_step(samples, vault, initial, established=established)
        assert_scores_match(samples, scores)
        keys = {tuple(row) for row in samples.execute(keys_sql)}
        for step in sequence["steps"]:
            unverified = step.get("unverified")
            if established and unverified:
                # The refresh path verifies the profile before the credential switches.
                predicate = "WHERE collection<>'personal_info'" if unverified == "refresh" else ""
                before = {table: table_rows(samples, table, predicate=predicate if table == "oura_document" else "")
                          for table in TABLES}
            if step["kind"] == "partial":
                previous_records = activity_records(samples)
                additions = {doc["id"]: doc for doc in step["records"] if "id" in doc and doc["id"] not in previous_records}
                inserted_days = {doc["day"] for doc in additions.values()}
                untouched = samples_outside(samples, inserted_days)
            run_step(samples, vault, step, established=established)
            if step["kind"] == "partial":
                records = activity_records(samples)
                assert previous_records.items() <= records.items()
                assert {ident: json.loads(row["record_json"]) for ident, row in records.items()
                        if ident not in previous_records} == additions
                assert samples_outside(samples, inserted_days) == untouched
            if established:
                assert_no_b_data(samples)  # (i)
            else:
                assert not samples.execute("SELECT 1 FROM settings WHERE key='oura_account_id'").fetchone()
            assert_scores_match(samples, scores)  # (ii)
            if established and unverified:
                after = {table: table_rows(samples, table, predicate=predicate if table == "oura_document" else "")
                         for table in TABLES}
                assert after == before  # (iii)
            actual_keys = {tuple(row) for row in samples.execute(keys_sql)}
            assert keys <= actual_keys  # (iv)
            keys = actual_keys
        if established:
            run_step(samples, vault, final, established=True)
            assert_no_b_data(samples)
            assert_scores_match(samples, scores)
            assert keys <= {tuple(row) for row in samples.execute(keys_sql)}
            with (closing(open_samples(tmp_path / "oracle-samples.db")) as oracle_samples,
                  closing(open_vault(tmp_path / "oracle-vault.db")) as oracle_vault):
                for step in (initial, *sequence["steps"], final):
                    if not step.get("unverified"):
                        run_step(oracle_samples, oracle_vault, step, established=True)
                assert oracle_state(samples) == oracle_state(oracle_samples)  # (v)
    except AssertionError as exc:
        exc.add_note(f"seed={seed}, established={established}, sequence={sequence!r}")
        raise
