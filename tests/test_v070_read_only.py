"""Public extension reads preserve samples.db and the files around it."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from caduceus import ops
from caduceus.core.db import connect
from caduceus.health import oura_ext

ROOT = Path(__file__).resolve().parents[1]
_WAL = {"samples.db-wal", "samples.db-shm"}
_CRASH = """
import io
import os
import socket
import sys
sys.path.insert(0, sys.argv[1])
def deny(*args, **kwargs):
    raise AssertionError("offline synthetic replay")
socket.getaddrinfo = socket.create_connection = deny
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = deny
from caduceus import ops
from caduceus.health import oura, oura_auth
setattr(oura_auth, "load_token", lambda **_: {
    "access_token": "fixture", "expires_at": 4_000_000_000, "scope": ["daily"]
})
setattr(oura_auth, "access_token", lambda *_a, **_k: "fixture")
def opener(request, **_):
    return io.BytesIO(b'{"data":[]}')
oura.open_request = opener
oura.recompute_rollups = lambda *_a, **_k: os._exit(73)
ops.capture_tool(None, {"op": "sync", "source": "oura"})
raise AssertionError("the hard exit was not reached")
"""
_READ = """
import json
import os
from pathlib import Path
import socket
import sys
sys.path.insert(0, sys.argv[1])
def deny(*args, **kwargs):
    raise AssertionError("offline synthetic replay")
socket.getaddrinfo = socket.create_connection = deny
socket.socket.connect = socket.socket.connect_ex = socket.socket.sendto = deny
from caduceus import ops
root = Path(os.environ["CADUCEUS_DATA_DIR"])
before = sorted(p.name for p in root.iterdir())
if sys.argv[2] == "settings":
    ops.capture_tool(None, {"op": "settings"})
else:
    ops.command(None, "oura status")
print(json.dumps([before, sorted(p.name for p in root.iterdir())]))
"""


@pytest.mark.parametrize("operation", ["settings", "status"])
def test_r1_first_read_preserves_v051_file_list(tmp_path, operation):
    import json

    def snapshot(checkout, directory):
        env = dict(os.environ, CADUCEUS_DATA_DIR=str(directory), HERMES_HOME=str(tmp_path / "synthetic-hermes"))
        killed = subprocess.run([sys.executable, "-I", "-B", "-c", _CRASH, str(checkout)], env=env)
        assert killed.returncode == 73
        result = subprocess.check_output(
            [sys.executable, "-I", "-B", "-c", _READ, str(checkout), operation], env=env)
        return json.loads(result)

    before, after = snapshot(ROOT, tmp_path / "candidate")
    assert _WAL <= set(before)
    reference = os.environ.get("CADUCEUS_V070_BASE051")
    if reference:
        assert [before, after] == snapshot(Path(reference), tmp_path / "base051")
    else:
        # The real 0.5.1 replay retains all sample files and closes the vault's WAL files.
        assert after == [path for path in before if path not in {"vault.db-wal", "vault.db-shm"}]


@pytest.mark.parametrize("existing", [False, True])
def test_extension_reads_skip_initialization_and_copy(data_dir, fake_ctx, monkeypatch, existing):
    path = data_dir / "samples.db"
    if existing:
        db = connect(path)
        try:
            db.execute("CREATE TABLE fixture(value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('synthetic')")
        finally:
            db.close()
    before = sorted(p.name for p in data_dir.glob("samples.db*"))
    payload = path.read_bytes() if existing else None

    def forbidden(*_args, **_kwargs):
        pytest.fail("extension read used writable sample initialization")

    monkeypatch.setattr(ops, "open_samples", forbidden)
    monkeypatch.setattr(oura_ext, "copy_v060", forbidden)
    settings = ops.capture_tool(fake_ctx, {"op": "settings"})
    assert settings["health_sources"]["oura"]["extension"] == {}
    assert "Oura extension: no pass recorded." in ops.command(fake_ctx, "oura status")
    assert ops.trend_tool(fake_ctx, {"op": "oura", "collection": "heartrate"})["records"] == []
    assert ops.trend_tool(fake_ctx, {"op": "tags", "metric": "steps"})["tags"] == []
    assert ops.trend_tool(fake_ctx, {"op": "series", "metric": "heart_rate_oura"})["points"] == []
    assert ops.trend_tool(fake_ctx, {"op": "compare", "metric": "session_count", "pivot": "2026-03-05"})[
        "after"]["n_days"] == 0
    assert sorted(p.name for p in data_dir.glob("samples.db*")) == before
    if existing:
        assert path.read_bytes() == payload
        with oura_ext.read_samples() as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM fixture")
