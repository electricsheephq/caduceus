"""Generate and time the synthetic A7 fixture. This program is not collected by pytest."""
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import time as timer
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 3, 25)
DAY = timedelta(days=1)
WIDTH = 3650
FIRST = TODAY - (WIDTH - 1) * DAY
FIRST_UTC = datetime.combine(FIRST, time.min, timezone.utc)
N = WIDTH * 288


def deny(*_args, **_kwargs):
    raise AssertionError("A7 uses synthetic replies only")


def offset(day):
    if day < TODAY - 200 * DAY:
        return timezone.utc
    if day < TODAY - 75 * DAY:
        return timezone(timedelta(hours=2))
    return timezone(timedelta(hours=-5))


def _utc_step(moment):
    return int((moment - FIRST_UTC).total_seconds() // 300)


def opener(request, **_kwargs):
    route = urlsplit(request.full_url)
    collection = route.path.rsplit("/", 1)[-1]
    if collection == "personal_info":
        return BytesIO(b'{"id":"fixture-owner"}')
    if not route.query:
        return BytesIO(b'{"data":[]}')
    first, last = (date.fromisoformat(value[0][:10]) for value in parse_qs(route.query).values())
    if collection == "heartrate":
        i = max(0, _utc_step(datetime.combine(first, time.min, timezone.utc)))
        final = min(N, _utc_step(datetime.combine(last, time.min, timezone.utc)))
        records = [{"timestamp": (FIRST_UTC + timedelta(minutes=5 * j)).isoformat(), "bpm": 50 + j % 20}
                   for j in range(i, final)]
        return BytesIO(json.dumps({"data": records}).encode())
    first, last = max(FIRST, first), min(TODAY, last - DAY)
    records = []
    for index in range((last - first).days + 1):
        day = first + index * DAY
        label = day.isoformat()
        start = datetime.combine(day, time(1), offset(day)).isoformat()
        record = {"id": f"{collection}-{label}", "day": label}
        score = 60 + day.toordinal() % 20
        if collection in ("daily_readiness", "daily_activity", "daily_sleep"):
            record.update(score=score, contributors={"restfulness": 70})
        elif collection == "sleep":
            record.update(type="long_sleep", bedtime_start=start, total_sleep_duration=25200, average_hrv=61,
                          sleep_phase_5_min="1" * 24 + "2" * 36 + "3" * 24,
                          hrv={"interval": 300, "timestamp": start, "items": [40, 60, 80] * 28})
        elif collection in ("session", "workout"):
            record.update(start_datetime=start, end_datetime=datetime.combine(day, time(1, 10), offset(day)).isoformat())
        elif collection == "tag":
            record.update(tags=["exercise"], timestamp=start)
        elif collection == "sleep_time":
            record.update(recommendation="earlier")
        else:
            continue
        records.append(record)
    return BytesIO(json.dumps({"data": records}).encode())


class FixedDate(date):
    @classmethod
    def today(cls):
        return cls.fromisoformat(str(TODAY))


class Ctx:
    def get_config(self, key, default=None):
        return {"oura_backfill_days": WIDTH, "privacy_level": "open"}.get(key, default)


def configure():
    sys.path.insert(0, str(ROOT))
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            setattr(socket.socket, name, deny)
    socket.getaddrinfo = deny
    from caduceus import ops
    from caduceus.core import sources
    from caduceus.health import oura, oura_auth, oura_ext

    def fixed(_zone=None):
        return datetime.combine(TODAY, time(23), timezone.utc)

    class FixedDatetime(datetime):
        now = staticmethod(fixed)

    oura.datetime = FixedDatetime
    ops.date = FixedDate
    sources.now_iso = lambda: fixed().isoformat()
    oura_ext._now = fixed
    setattr(oura_auth, "load_token", lambda **_: {
        "access_token": "fixture", "expires_at": 4_000_000_000, "scope": oura_auth.DEFAULTS["oura_scopes"]
    })
    setattr(oura_auth, "access_token", lambda *_a, **_k: "fixture")
    oura.open_request = oura_auth.open_request = opener
    return ops


def counts():
    result = {}
    for filename in ("vault.db", "samples.db"):
        with closing(sqlite3.connect(str(Path(os.environ["CADUCEUS_DATA_DIR"]) / filename))) as conn:
            for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                table = '"' + name.replace('"', '""') + '"'
                result[f"{filename}:{name}"] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return result


def build(ops, *, resume=False):
    from caduceus.core.jobs import join
    from caduceus.health.oura_ext import JOB

    assert (Path(os.environ["CADUCEUS_DATA_DIR"]) / "samples.db").exists() == resume
    result = ops.capture_tool(Ctx(), {"op": "sync", "source": "oura"})
    assert result["status"] == "succeeded", result["status"]
    assert join(JOB, timeout=190)
    extension = ops.capture_tool(Ctx(), {"op": "settings"})["health_sources"]["oura"]["extension"]
    assert extension["last_pass"]["status"] == "ok", extension["last_pass"]
    rows = counts()
    assert rows["samples.db:oura_ext_series"] == N
    print(json.dumps({"rows": rows, "series_target": N}, sort_keys=True))


def seed_signal_history(db):
    """Materialize A7's stored series and documents, plus the 0.8.0 input fields, without running sync."""
    from types import SimpleNamespace

    from caduceus.core.db import write_txn
    from caduceus.health import oura_ext, trends

    first_us = oura_ext.timestamp_us(FIRST_UTC)
    with write_txn(db):
        db.execute("WITH RECURSIVE ticks(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM ticks WHERE i+1<?) "
                   "INSERT INTO oura_ext_series "
                   "SELECT 'fixture-' || i, 'heartrate', ?+i*300000000, 50+i%20, NULL, i+1, NULL, 'v060', NULL, i+1 FROM ticks",
                   (N, first_us))
        for collection in ("daily_readiness", "daily_activity", "daily_sleep", "sleep", "workout", "tag", "sleep_time"):
            request = SimpleNamespace(full_url=f"/{collection}?start_date={FIRST}&end_date={TODAY + DAY}")
            for record in json.load(opener(request))["data"]:
                day = date.fromisoformat(record["day"])
                variation = day.toordinal() % 9
                if collection == "sleep":
                    end = datetime.combine(day, time(8), offset(day))
                    record.update(bedtime_end=end.isoformat(), lowest_heart_rate=54 + variation,
                                  average_breath=13 + variation / 3)
                elif collection == "daily_readiness":
                    record["temperature_deviation"] = variation / 10
                db.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) "
                           "VALUES (1,?,?,?,?,?)",
                           (collection, record["id"], str(day), json.dumps(record), str(TODAY)))
        for index in range(WIDTH):
            label = str(FIRST + index * DAY)
            for metric, base in (("hrv", 40), ("resting_heart_rate", 56)):
                db.execute("INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
                           "local_day,value,dedupe_key) VALUES (1,'apple',?,'fixture-watch',?,?,?,0,?,?,?)",
                           (trends.type_id(metric), trends.METRICS[metric][1], label, label, label, base + index % 9,
                            f"{metric}-{label}"))
    assert db.execute("SELECT count(*) FROM oura_ext_series WHERE collection='heartrate'").fetchone()[0] == N


def _prefix(i):
    cycles, tail = divmod(i, 20)
    return 50 * i + 190 * cycles + tail * (tail - 1) // 2


def check_scores(result):
    assert len(result["days"]) == 31
    for i, record in enumerate(result["days"]):
        day = TODAY - (30 - i) * DAY
        assert record["day"] == str(day)
        for collection in ("daily_readiness", "daily_activity", "daily_sleep"):
            assert record[collection]["score"] == 60 + day.toordinal() % 20
        assert record["sleep_time"]["recommendation"] == "earlier"
        assert record["tags"][0]["tags"] == ["exercise"]


def check_series(result):
    assert len(result["points"]) == 365
    for i, record in enumerate(result["points"]):
        day = TODAY - (364 - i) * DAY
        a, b = [datetime.combine(d, time.min, offset(d)) for d in (day, day + DAY)]
        low, high = max(0, _utc_step(a)), min(N, _utc_step(b))
        assert record["day"] == str(day)
        assert abs(record["value"] - (_prefix(high) - _prefix(low)) / (high - low)) < 1e-10
        assert record["min"] == 50 and record["max"] == 69


def measure(which):
    from caduceus.tools import make_handler

    args = {
        "scores": {"op": "scores", "from": str(TODAY - 30 * DAY), "to": str(TODAY)},
        "series": {"op": "series", "metric": "heart_rate_oura", "bucket": "day",
                   "start": str(TODAY - 364 * DAY), "end": str(TODAY)},
        "metrics": {"op": "metrics"},
    }
    call = make_handler("caduceus_trend", Ctx())
    load = os.getloadavg()
    start = timer.perf_counter()
    returned = call(args[which])
    elapsed = timer.perf_counter() - start
    result = json.loads(returned)
    if which == "scores":
        check_scores(result)
    elif which == "series":
        check_series(result)
    else:
        assert any(row["metric"] == "heart_rate_oura" for row in result["metrics"])
    print(json.dumps({"operation": which, "tool_seconds": elapsed, "load": load}, sort_keys=True))


if __name__ == "__main__":
    os.environ["CADUCEUS_DATA_DIR"] = sys.argv[2]
    os.environ["HERMES_HOME"] = str(Path(sys.argv[2]) / "unused-hermes")
    action = sys.argv[1]
    operations = configure()
    if action in ("build", "resume"):
        build(operations, resume=action == "resume")
    else:
        measure(action)
