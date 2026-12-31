"""Extension transaction lifetime and job admission on synthetic samples."""
from contextlib import closing, contextmanager
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread, current_thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

from caduceus import ops
from caduceus.core import jobs
from caduceus.core.db import open_samples
from caduceus.health import oura_ext as ext, trends
from test_v070_oura_pass import MARCH, _legacy_sample, _reading, provider
from typed_commands import with_code

ROOT = Path(__file__).resolve().parents[1]


def test_a1_no_connection_during_network_fetch(samples, provider, monkeypatch):
    active = set()
    connect = ext.connect
    read_samples = ext.read_samples

    class Tracked:
        def __init__(self, path):
            self.db = connect(path)
            active.add(self)

        def __getattr__(self, name):
            return getattr(self.db, name)

        def close(self):
            self.db.close()
            active.remove(self)

    @contextmanager
    def read(path=None):
        with read_samples(path) as db:
            if db is not None:
                active.add(db)
            try:
                yield db
            finally:
                if db is not None:
                    active.remove(db)

    def opener(request, **kwargs):
        assert not active
        return provider(request, **kwargs)

    monkeypatch.setattr(ext, "connect", Tracked)
    monkeypatch.setattr(ext, "read_samples", read)
    provider.routes["heartrate"] = [_reading(MARCH, 60)]
    result = ext.run_pass(ext.samples_path(), ("heartrate",), 15, MARCH, opener=opener)
    assert result["status"] == "ok"
    assert len(provider.windows("heartrate")) >= 3
    assert not active


def test_extension_waits_for_frozen_samples_close(data_dir, provider, monkeypatch):
    path = data_dir / "samples.db"
    closing_allowed, closed = Event(), Event()
    is_file = Path.is_file
    join_thread = Thread.join
    frozen_thread = []

    def sidecar_is_file(candidate):
        if not closed.is_set():
            if candidate == data_dir / "samples.db-wal":
                return True
            if candidate == data_dir / "samples.db-shm":
                closing_allowed.set()
                return False
        return is_file(candidate)

    def join_at_handoff(thread, timeout=None):
        if frozen_thread and thread is frozen_thread[0]:
            closing_allowed.set()
        return join_thread(thread, timeout=timeout)

    def frozen():
        frozen_thread.append(current_thread())
        with closing(open_samples()):
            ext.start_extension("succeeded", ("heartrate",), 1, MARCH)
            assert closing_allowed.wait(5)
        closed.set()

    monkeypatch.setattr(Path, "is_file", sidecar_is_file)
    monkeypatch.setattr(Thread, "join", join_at_handoff)
    monkeypatch.setattr(ext.oura_auth, "open_request", provider)
    provider.routes["heartrate"] = [_reading(MARCH, 62)]
    assert jobs.submit("oura-sync", frozen, wait_s=6)["state"] == "done"
    assert jobs.join(ext.JOB, timeout=5)

    with ext.read_samples(path) as db:
        assert json.loads(ext._state(db, "last_pass"))["status"] == "ok"
        assert [tuple(row) for row in db.execute("SELECT value,account_id FROM oura_ext_series")] == [(62, "person-a")]
    assert provider.requests[0][0] == "personal_info"


@pytest.mark.parametrize("from_sync", [True, False], ids=["originating-sync", "outside-job"])
def test_extension_handoff_ignores_reused_job_key(data_dir, fake_ctx, provider, monkeypatch, from_sync):
    with closing(open_samples()):
        pass
    dispatch, release_later, entered_pass, release_pass = Event(), Event(), Event(), Event()
    elapsed = [0]
    submit = jobs.submit

    def delayed_submit(key, fn, **kwargs):
        def wait_for_reuse():
            assert dispatch.wait(10)
            return fn()

        return submit(key, wait_for_reuse if key == ext.JOB else fn, **kwargs)

    def personal(_query):
        entered_pass.set()
        assert release_pass.wait(10)
        return {"id": "person-a"}

    def start():
        ext.start_extension("succeeded", ("heartrate",), 1, MARCH)

    monkeypatch.setattr(jobs, "submit", delayed_submit)
    monkeypatch.setattr(ext, "time", SimpleNamespace(monotonic=lambda: elapsed[0], time=ext.time.time))
    monkeypatch.setattr(ext.oura_auth, "open_request", provider)
    provider.personal = personal

    try:
        if from_sync:
            assert submit("oura-sync", start, wait_s=5)["state"] == "done"
        assert submit("oura-sync", lambda: release_later.wait(10), wait_s=0)["state"] == "running"
        if not from_sync:
            start()
        dispatch.set()
        assert entered_pass.wait(3), "extension waited for the later sync instead of entering its pass"
        assert jobs.is_active("oura-sync")

        release_later.set()
        assert jobs.join("oura-sync", timeout=5)
        assert ops.capture_tool(fake_ctx, {"op": "replay"})["status"] == "blocked"
        assert ext.RUN_SECONDS == 180
        elapsed[0] = 180
    finally:
        dispatch.set()
        release_later.set()
        release_pass.set()
        assert jobs.join("oura-sync", timeout=5)
        assert jobs.join(ext.JOB, timeout=5)

    with ext.read_samples(data_dir / "samples.db") as db:
        result = json.loads(ext._state(db, "last_pass"))
        assert result["status"] == "failed" and "time limit" in result["warnings"][0]
    assert ops.capture_tool(fake_ctx, {"op": "replay"})["status"] == "nothing_to_replay"


def _hold_pass(provider):
    waiting, release = Event(), Event()

    def opener(request, **kwargs):
        if request.full_url.endswith("/personal_info"):
            waiting.set()
            assert release.wait(5)
        return provider(request, **kwargs)

    jobs.submit(ext.JOB, lambda: ext.run_pass(ext.samples_path(), ("heartrate",), 1, MARCH, opener=opener), wait_s=0)
    assert waiting.wait(5)
    return release


def test_a1_erase_refused_until_extension_finishes(data_dir, fake_ctx, provider):
    with closing(open_samples()):
        pass
    release = _hold_pass(provider)
    try:
        assert "still running" in with_code(lambda line: ops.command(fake_ctx, line), "erase")
        assert (data_dir / "samples.db").is_file()
    finally:
        release.set()
        assert jobs.join(ext.JOB, timeout=5)
    assert "Erased the Caduceus vault" in with_code(lambda line: ops.command(fake_ctx, line), "erase")
    assert not (data_dir / "samples.db").exists()


def test_ax4_stale_rollup_waits_for_extension_job(samples, fake_ctx, provider):
    later = MARCH + timedelta(days=1)  # the ranking decides every day but Apple's last one
    for source, value, day in (("apple", 1000, MARCH), ("oura", 1200, MARCH), ("apple", 1, later)):
        samples.execute(
            "INSERT INTO sample(source_id,provider,type,source_name,unit,start_utc,end_utc,tz_offset_min,"
            "local_day,value,dedupe_key) VALUES (1,?,?,?,'count',?,?,0,?,?,?)",
            (source, trends.type_id("steps"), source, str(day), str(day), str(day), value, f"{source}/{day}"),
        )
    trends.recompute_rollups(samples)
    release = _hold_pass(provider)
    try:
        fake_ctx.config["source_preference"] = ["steps:oura,apple"]
        request = {"op": "series", "metric": "steps", "bucket": "day"}
        assert ops.trend_tool(fake_ctx, request)["points"][0]["value"] == 1000
    finally:
        release.set()
        assert jobs.join(ext.JOB, timeout=5)
    assert ops.trend_tool(fake_ctx, request)["points"][0]["value"] == 1200


def test_a2_kill_during_copy_leaves_original_and_no_marker(samples):
    samples.execute("DELETE FROM oura_ext_state WHERE key='migration:v060_copy'")
    _legacy_sample(samples, "legacy-a", "2026-03-01T12:00:00Z", 50)
    _legacy_sample(samples, "legacy-b", "2026-03-01T12:00:00.500000Z", 60)
    child = """
import os
import sys
sys.path.insert(0, sys.argv[1])
from caduceus.core.db import open_samples
from caduceus.health import oura_ext
oura_ext._verify_copy = lambda *_: os._exit(73)
open_samples()
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", child, str(ROOT)], timeout=15)
    assert result.returncode == 73
    assert samples.execute("SELECT COUNT(*) FROM sample").fetchone()[0] == 2
    assert samples.execute("SELECT COUNT(*) FROM oura_ext_series").fetchone()[0] == 0
    assert ext._state(samples, "migration:v060_copy") is None
    ext.copy_v060(samples)
    assert samples.execute("SELECT COUNT(*) FROM oura_ext_series").fetchone()[0] == 2
    assert ext._state(samples, "migration:v060_copy") == "1"


def test_ax2_competing_verified_accounts_bind_inside_publication(samples, tmp_path):
    child = """
from datetime import date
from pathlib import Path
import io
import json
import socket
import sys
from time import monotonic, sleep
sys.path.insert(0, sys.argv[1])
def deny(*args, **kwargs):
    raise AssertionError("offline synthetic replay")
socket.getaddrinfo = socket.create_connection = deny
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = deny
from caduceus.health import oura_auth, oura_ext as ext
gate, account = Path(sys.argv[2]), sys.argv[3]
setattr(oura_auth, "load_token", lambda **_: {
    "access_token": "fixture", "expires_at": 4_000_000_000,
})
def opener(request, **_):
    if request.full_url.endswith("/personal_info"):
        return io.BytesIO(json.dumps({"id": account}).encode())
    return io.BytesIO(json.dumps({"data": [{"timestamp": "2026-03-01T12:00:00Z",
                                                      "bpm": 60 if account == "a" else 90}]}).encode())
verify = ext._verify
def gated(client, access):
    observed, document = verify(client, access)
    with ext.read_samples() as db:
        assert ext._state(db, "account_id") is None
    (gate / (account + ".ready")).touch()
    now = monotonic()
    while not (gate / (account + ".release")).exists():
        assert monotonic() - now < 10
        sleep(0.01)
    return observed, document
ext._verify = gated
result = ext.run_pass(ext.samples_path(), ("heartrate",), 1, date(2026, 3, 1), opener=opener)
print(json.dumps(result["status"]))
"""
    gate = tmp_path / "account-gates"
    gate.mkdir()
    children = {
        account: subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", child, str(ROOT), str(gate), account],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=os.environ.copy(),
        )
        for account in ("a", "b")
    }

    def finish(account, expected):
        (gate / (account + ".release")).touch()
        out, err = children[account].communicate(timeout=10)
        assert children[account].returncode == 0, err
        assert json.loads(out) == expected

    try:
        start = monotonic()
        while not all((gate / (account + ".ready")).is_file() for account in children):
            assert monotonic() - start < 10
            assert all(process.poll() is None for process in children.values())
            sleep(0.01)
        finish("a", "ok")
        prior = (ext._state(samples, "seq"), ext._state(samples, "frontier:heartrate"))
        finish("b", "held")
        assert (ext._state(samples, "seq"), ext._state(samples, "frontier:heartrate")) == prior
        assert ext._state(samples, "account_id") == "a"
        assert [tuple(row) for row in samples.execute("SELECT value,account_id FROM oura_ext_series")] == [(60, "a")]
    finally:
        for process in children.values():
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
