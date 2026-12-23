"""Isolated product replay for the standing O1 cases, with synthetic Oura replies."""
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import random
import socket
import sys
from threading import Event
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

DAY = timedelta(days=1)
SCOPES = ["daily", "workout", "heartrate", "spo2", "heart_health", "stress",
          "tag", "session", "personal", "ring_configuration"]
EXTRA = {"heartrate", "enhanced_tag", "tag", "session", "rest_mode_period", "sleep_time", "ring_battery_level",
         "ring_configuration", "personal_info"}

# The standing sequence generator comes from 5388c81:tests/test_v061_oura_sequences.py.
SEED = 6102
# The two extra seeds delete a session and a workout during partial reads.
SEEDS = (*range(SEED, SEED + 64), 6170, 6296)
TODAY = date(2024, 3, 10)
BACKFILL = 93
DAYS = tuple((TODAY - timedelta(days=offset)).isoformat() for offset in (92, 4, 3, 2, 1, 0))
B_SCORE = 19
DAILY = {"daily_activity": "activity_score", "daily_readiness": "readiness_score"}
COLLECTIONS = (*DAILY, "sleep", "session", "workout")
UNVERIFIED_PATHS = ("no-scope", "403", "refresh")
READS = (("complete", "partial", "cancelled") +
         tuple(f"{path}-{reply}" for path in UNVERIFIED_PATHS for reply in ("empty", "b")))
OPERATIONS = ("add", "revise", "move", "omit", "double", "reissue")
EVENTS = ("session", "workout")
OFFSETS = {
    "utc": ("+00:00",),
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


def deny(*_args, **_kwargs):
    raise AssertionError("offline replay")


class ReplayAuth:
    """Synthetic scopes, one rejected bearer and the extension verification receipt."""

    def __init__(self):
        self.begin(None)

    def begin(self, mode):
        self.mode = mode
        self.bearer = "fixture"
        self.scopes = [scope for scope in SCOPES if mode != "no-scope" or scope != "personal"]
        self.provider_calls = []
        self.frozen_calls = None
        self.unauthorized = 0
        self.personal_status = []
        self.verified = []
        self.core_started = False
        self.account_checks = 0

    def load_token(self, **_):
        return {"access_token": self.bearer, "expires_at": 4_000_000_000, "scope": self.scopes}

    def access(self, _ctx, *, rejected=None):
        self.provider_calls.append(bool(rejected))
        if self.mode == "refresh" and rejected is not None:
            assert rejected == self.bearer == "fixture"
            self.bearer = "fixture-refreshed"
        return self.bearer

    def start_core(self):
        """Tolerate one account request before the core sync, and nothing else."""
        assert self.account_checks <= 1 and self.provider_calls == []
        self.verified.clear()
        self.core_started = True

    def response(self, request, collection):
        if collection == "personal_info" and not self.core_started:
            self.account_checks += 1
            if self.mode in ("403", "refresh"):
                raise HTTPError(request.full_url, 403 if self.mode == "403" else 401, "synthetic", {}, None)
            return io.BytesIO(b'{"id":"fixture-owner"}')
        if collection == "personal_info":
            if self.mode == "403":
                self.personal_status.append(403)
                raise HTTPError(request.full_url, 403, "synthetic", {}, None)
            if self.mode == "refresh":
                assert request.get_header("Authorization") == "Bearer fixture-refreshed"
            self.personal_status.append(200)
            return io.BytesIO(b'{"id":"fixture-owner"}')
        if self.mode == "refresh" and request.get_header("Authorization") == "Bearer fixture":
            self.unauthorized += 1
            raise HTTPError(request.full_url, 401, "synthetic", {}, None)
        return None

    @contextmanager
    def observe(self, extension):
        if self.mode is None or extension is None:
            yield
            return
        verify = extension._verify

        def observed(*args):
            ident, record = verify(*args)
            self.verified.append(ident == "fixture-owner" if ident is not None else None)
            return ident, record

        extension._verify = observed
        try:
            yield
        finally:
            extension._verify = verify

    def check(self, extension, oura_auth):
        if self.mode is None:
            return
        assert self.provider_calls == self.frozen_calls
        if self.mode == "refresh":
            assert self.unauthorized == self.provider_calls.count(True) == 1
            assert oura_auth.load_token()["access_token"] == "fixture-refreshed"
        if self.mode == "no-scope":
            assert "personal" not in oura_auth.status()["scopes"]
        if extension is not None:
            assert self.personal_status == [403 if self.mode == "403" else 200], (self.mode, self.personal_status)
            assert self.verified == ([None] if self.mode == "403" else [True]), (self.mode, self.verified)


def replay(tree, seed, offsets, inclusive, *, prepare=False):
    sys.path.insert(0, str(tree))
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            setattr(socket.socket, name, deny)
    socket.getaddrinfo = deny
    from caduceus import ops
    from caduceus.core import db, jobs, sources
    from caduceus.health import oura, oura_auth, trends
    assert Path(oura.__file__).is_relative_to(tree)
    current = TODAY
    call_clock = datetime(2024, 3, 10, 4, tzinfo=timezone.utc)

    class ClockDate(date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(str(current))

    class ClockDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return call_clock.astimezone(tz) if tz else call_clock.replace(tzinfo=None)

    class Context:
        def get_config(self, key, default=None):
            return BACKFILL if key == "oura_backfill_days" else default

    ctx = Context()
    ops.date = trends.date = ClockDate
    oura.datetime = ClockDatetime
    sources.now_iso = lambda: call_clock.isoformat()
    connect = db.connect

    def fixed_sql_time(path):
        conn = connect(path)
        conn.create_function("strftime", 2, lambda fmt, _: call_clock.strftime(fmt))
        return conn

    db.connect = fixed_sql_time
    auth = ReplayAuth()
    oura_auth.load_token = auth.load_token
    oura_auth.time.time = lambda: call_clock.timestamp()
    requests = []
    step = {}
    cancel = Event()

    def opener(request, **_):
        split = urlsplit(request.full_url)
        collection = split.path.rsplit("/", 1)[-1]
        args = parse_qs(split.query)
        requests.append((collection, args))
        response = auth.response(request, collection)
        if response is not None:
            return response
        if collection == step.get("transport"):
            raise HTTPError(request.full_url, step.get("code", 403), "synthetic", {}, None)
        first = (args.get("start_date") or args.get("start_datetime") or [None])[0]
        last = (args.get("end_date") or args.get("end_datetime") or [None])[0]
        rows = [r for r in step.get("records", {}).get(collection, ())
                if first is None or first <= r["day"] and (r["day"] <= last if inclusive else r["day"] < last)]
        if (step.get("partial") or "").replace("session", "workout") == collection:
            rows.append({"day": first})
        return io.BytesIO(json.dumps({"data": rows}).encode())

    progress = sources.update_progress
    sync = oura.sync_oura
    frozen_result = None

    def trigger(*args, **kwargs):
        progress(*args, **kwargs)
        point = step.get("cancel_after", "").replace("session", "workout")
        frozen = [coll for coll, _ in requests if coll in oura.COLLECTIONS and coll not in EXTRA]
        if point and frozen and frozen[-1] == point:
            cancel.set()

    def invoke(*args, **kwargs):
        nonlocal frozen_result
        kwargs.pop("reread_days", None)  # O1 proves the default core
        auth.start_core()
        result = sync(*args, **kwargs, cancel=cancel)
        frozen_result = result.as_dict()
        auth.frozen_calls = auth.provider_calls[:]
        return result

    ctor = oura.OuraClient.__init__

    def no_wait(client, provider, **kwargs):
        kwargs["sleep"] = lambda _seconds: None
        ctor(client, provider, **kwargs)

    oura.OuraClient.__init__ = no_wait
    oura.open_request = oura_auth.open_request = opener
    oura_auth.access_token = auth.access
    oura.sync_oura = invoke
    sources.update_progress = trigger

    if prepare:
        step = {"records": seeded_sequence(6102, "travel")["initial"]}
        output = ops.capture_tool(ctx, {"op": "sync", "source": "oura"})
        assert output["status"] == "succeeded"
        return

    root = Path(os.environ["CADUCEUS_DATA_DIR"])
    metrics = [metric for fields in oura._DAY_FIELDS.values() for metric in fields] + ["sleep_hours"]

    def snapshot():
        def trend(op, **extra):
            return ops.trend_tool(ctx, {"op": op, **extra})

        initial_files = sorted(p.name for p in root.iterdir()) if root.exists() else []
        setting = ops.capture_tool(ctx, {"op": "settings"})["health_sources"]["oura"]
        status_files = sorted(p.name for p in root.iterdir())
        setting.pop("extension", None)
        status = ops.command(ctx, "oura status").split("\nOura extension:", 1)[0]
        command_files = sorted(p.name for p in root.iterdir())
        dates = {"from": str(TODAY - 7 * DAY), "to": str(TODAY)}
        # Run the actual public operations on a single initialized connection pair per frame.
        # Settings and status above run with normal connection lifetimes, before this batch.
        class Lease:
            def __init__(self, conn):
                self.conn = conn

            def __getattr__(self, name):
                return getattr(self.conn, name)

            def close(self):
                pass

        original_vault, original_samples = ops.open_vault, ops.open_samples
        with closing(db.open_vault()) as v, closing(db.open_samples()) as s:
            ops.open_vault, ops.open_samples = (lambda: Lease(v)), (lambda: Lease(s))
            try:
                scores = trend("scores", **dates)
                for day in scores["days"]:
                    for name in ("sleep_time", "rest_mode", "tags"):
                        day.pop(name, None)
                scores["days"] = [day for day in scores["days"] if len(day) > 1]
                for name in ("withheld", "withheld_note"):
                    scores.pop(name, None)
                discovery = trend("metrics")
                if hasattr(ops, "oura_metrics"):
                    registry = ops.oura_metrics.NEW_METRICS
                    discovery["metrics"] = [row for row in discovery["metrics"] if row["metric"] not in registry]
                outputs = {
                    "scores": scores, "metrics": discovery, "check": trend("check"), "settings": setting, "status": status,
                    "session_plan": ops.capture_tool(ctx, {"op": "session_plan"}),
                    "series": {metric: [trend("series", metric=metric, bucket=b) for b in ("day", "week", "month")]
                               for metric in metrics},
                    "compare": {metric: trend("compare", metric=metric, pivot=str(TODAY)) for metric in metrics},
                }
            finally:
                ops.open_vault, ops.open_samples = original_vault, original_samples
        assert jobs.join("rollup-rebuild", timeout=10)
        state = {}
        for name, open_db in (("vault", db.open_vault), ("samples", db.open_samples)):
            with closing(open_db()) as conn:
                def _norm_obj(row):
                    tup = tuple(row)
                    if tup[1] == "import_run_once" and isinstance(tup[4], str):
                        sql = " ".join(tup[4].replace("'eva01_sync', ", "").replace("'phone_sync', ", "").split())
                        sql = sql.replace(" = ", "=").replace(", ", ",")
                        tup = (tup[0], tup[1], tup[2], 0, sql)
                    return tup
                from caduceus.health import trends as _trends
                # Mask only the historical and current default preference digests.
                _defaults = {_trends._version(
                    {m: tuple(p for p in v if p not in removed) for m, v in _trends.DEFAULT_PREFERENCE.items()})
                    for removed in ((), ("phone",), ("phone", "eva01"))}

                def _norm_row(table, row):
                    tup = tuple(row)
                    if table == "daily_rollup":
                        return tuple("trend/3+<default>" if v in _defaults else v for v in tup)
                    if table == "settings" and tup[0] == "clinical_replay":
                        return tup[0], tup[1].replace('"version": "2"', '"version": "1"'), *tup[2:]
                    return tup
                objects = [_norm_obj(row) for row in conn.execute(
                    "SELECT type,name,tbl_name,rootpage,sql FROM sqlite_master ORDER BY name")
                    if not row["tbl_name"].startswith("oura_ext_") and row["tbl_name"] != "health_history"]
                # The one table newer than the reference; an Oura sync must never write to it.
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='health_history'").fetchone():
                    assert conn.execute("SELECT count(*) FROM health_history").fetchone()[0] == 0
                state[name] = {
                    "sqlite_master": objects, "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
                    **{table: sorted((_norm_row(table, row) for row in conn.execute('SELECT * FROM "' + table + '"')),
                                     key=lambda row: json.dumps(row, default=str))
                       for typ, table, *_ in objects if typ == "table"},
                }
        state["files"] = {"before_reads": initial_files, "after_settings": status_files, "after_status": command_files,
                          "after_finishing": sorted(p.name for p in root.iterdir())}
        # The rollup version may move; a stored mark or an answer's version other than the tree's own still differs.
        if state["samples"]["user_version"] == trends.ROLLUP_MARK:
            state["samples"]["user_version"] = "current"
        return state, _comparable(outputs, trends.CALC_VERSION)

    sequence = seeded_sequence(seed, offsets)
    reads = [{"records": sequence["initial"]}]
    for item, retry in zip(sequence["steps"], sequence["retries"]):
        reads.extend([item, {"records": retry, "next_day": True}])
    reads.extend([{"records": sequence["final"], "transport": "daily_activity", "code": 503},
                  {"records": sequence["final"], "transport": "workout"},
                  {"records": sequence["final"], "next_day": True}])
    frames = [{"before": snapshot()}]
    extension = getattr(ops, "oura_ext", None)
    for index, step in enumerate(reads):
        if step.get("next_day"):
            current += DAY
        if offsets == "dst":
            call_clock -= timedelta(seconds=1)
        requests.clear()
        auth.begin(step.get("unverified"))
        cancel.clear()
        with auth.observe(extension):
            result = ops.capture_tool(ctx, {"op": "sync", "source": "oura"})
            assert jobs.join("oura-ext", timeout=60)
        auth.check(extension, oura_auth)
        assert all(coll in oura.COLLECTIONS or coll in EXTRA for coll, _ in requests)
        frames.append({"public": result, "frozen": frozen_result,
                       "requests": [request for request in requests if request[0] in oura.COLLECTIONS],
                       "provider_calls": auth.provider_calls[:], "snapshot": snapshot(), "index": index})
    return frames


def _comparable(value, version):
    if isinstance(value, dict):
        # source_policy and notes are text about the answer, not the answer: every number, day and unit is compared.
        return {key: "current" if key == "calc_version" and item == version else _comparable(item, version)
                for key, item in value.items() if key not in ("source_policy", "notes")}
    return [_comparable(item, version) for item in value] if isinstance(value, list) else value


def differences(left, right, path=()):
    if type(left) is not type(right):
        return path, left, right
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return path + ("keys",), sorted(left), sorted(right)
        for key in left:
            found = differences(left[key], right[key], path + (key,))
            if found:
                return found
    elif isinstance(left, list):
        if len(left) != len(right):
            return path + ("length",), len(left), len(right)
        for index, (a, b) in enumerate(zip(left, right)):
            found = differences(a, b, path + (index,))
            if found:
                return found
    elif left != right:
        return path, left, right
    return None


if __name__ == "__main__":
    checkout, seed, offsets, inclusive, prepare = sys.argv[1:]
    result = replay(Path(checkout), int(seed), offsets, bool(int(inclusive)), prepare=bool(int(prepare)))
    print(json.dumps(result, separators=(",", ":"), default=str))
