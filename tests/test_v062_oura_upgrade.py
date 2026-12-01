"""Exercise the actual predecessor releases in isolated subprocesses."""
import json
import os
from contextlib import closing
from datetime import date
from io import BytesIO
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
LEGACY = "f7dbe43fd8dd30d0f80c8d808cdfaebb7cfd2b27"
PREVIOUS = "48fabf7065210f49418770fb6bf73c9c7e172278"


def version_tree(tmp_path, release):
    if release == LEGACY and (provided := os.environ.get("CADUCEUS_TEST_V051_TREE")):
        return Path(provided).resolve()
    tree = tmp_path / release
    tree.mkdir()
    # Read only local objects: a partial clone must not fetch missing blobs during the test.
    command = ["git", "-c", "protocol.allow=never", "archive", release, "caduceus"]
    try:
        archive = subprocess.check_output(command, cwd=ROOT, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
                                          stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        import pytest

        pytest.fail(f"release {release} is not fully present in this clone; fetch full history first "
                    f"(git fetch --unshallow --refetch): {exc.stderr.decode(errors='replace').strip()}")
    with tarfile.open(fileobj=BytesIO(archive)) as source:
        # The data filter exists from Python 3.11.4; the archive is this repository's own history.
        source.extractall(tree, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    return tree


def run_version(tree, data, operation, variant):
    return json.loads(subprocess.check_output(
        [sys.executable, "-I", str(Path(__file__).resolve()), str(tree), str(data), operation, variant],
        cwd=ROOT, text=True))


def test_real_predecessors_open_and_restore_oura_observations(tmp_path):
    legacy = version_tree(tmp_path, LEGACY)
    previous = version_tree(tmp_path, PREVIOUS)
    for case, (version, variant) in enumerate(((legacy, "shared"), (previous, "shared"), (legacy, "new-only"))):
        vault_dir = tmp_path / f"case-{case}-{variant}"
        old = run_version(version, vault_dir, "seed", variant)
        candidate = run_version(ROOT, vault_dir, "upgrade", variant)
        stored = {tuple(row[:2]) for row in candidate["documents"]}
        assert {tuple(row[:2]) for row in old["documents"]} <= stored  # The upgrade keeps every seeded record.
        if variant == "shared":
            assert old["spo2"] == [["2024-03-05", 120, 96.0], ["2024-03-09", 120, 97.0]]
            assert candidate["spo2"] == old["spo2"] + [["2024-03-10", 540, 98.0]]
            assert candidate["observations"] == [["daily_spo2", "new", 540]]
            assert candidate["summary"] == {"spo2_sleep": [96.0, 97.0, 98.0]}
        else:
            assert candidate["summary"] == {"activity_average_met_minutes": [120.0]}
        downgraded = run_version(legacy, vault_dir, "read", variant)
        assert downgraded["observation_table"]
        for field in ("observations", "documents", "samples"):
            assert downgraded[field] == candidate[field]
        if variant == "new-only":
            assert downgraded["rollups"] == []
        else:
            assert downgraded["summary"] == candidate["summary"]
        restored = run_version(ROOT, vault_dir, "read", variant)
        assert restored == candidate


def work(tree, data, operation, variant):
    def offline(*args, **kwargs):
        raise AssertionError("upgrade fixtures are offline")

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(tree))
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            setattr(socket.socket, name, offline)
    socket.getaddrinfo = offline
    os.environ["CADUCEUS_DATA_DIR"] = str(data)
    os.environ["HERMES_HOME"] = str(data / "hermes")

    from caduceus.core.db import open_samples, open_vault
    from caduceus.health import oura
    from caduceus.tools import make_handler

    assert Path(oura.__file__).is_relative_to(tree)

    def rows(conn, query):
        return [list(row) for row in conn.execute(query)]

    def raw(samples):
        return rows(samples, "SELECT collection,document_id,day,record_json,source_id FROM oura_document "
                             "ORDER BY collection,document_id")

    def sleep(ident, day, offset):
        return {"id": ident, "day": day, "type": "long_sleep", "total_sleep_duration": 3600,
                "average_hrv": 45, "bedtime_start": f"{day}T03:00:00{offset}"}

    def spo2(ident, day, value):
        return {"id": ident, "day": day, "spo2_percentage": {"average": value}}

    def sync(samples, vault, records, scopes):
        def opener(request, **_):
            url = urlsplit(request.full_url)
            name = url.path.rsplit("/", 1)[-1]
            start, end = (parse_qs(url.query)[key][0] for key in ("start_date", "end_date"))
            return BytesIO(json.dumps({"data": [doc for doc in records.get(name, [])
                                                if start <= doc["day"] < end]}).encode())
        result = oura.sync_oura(oura.OuraClient(lambda: "synthetic", opener=opener), samples, vault, today=date(2024, 3, 10),
                                scopes=scopes, backfill_days=10)
        assert result.status == "succeeded", result.as_dict()

    def snapshot(samples):
        def table(name):
            return samples.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone() is not None
        observation_table = table("oura_observation")
        return dict(
            observation_table=observation_table,
            observations=rows(samples, "SELECT * FROM oura_observation ORDER BY collection,document_id")
            if observation_table else [],
            documents=raw(samples),
            samples=rows(samples, "SELECT source_id,type,local_day,start_utc,end_utc,tz_offset_min,value,value_text,dedupe_key "
                                   "FROM sample ORDER BY dedupe_key"),
            rollups=rows(samples, "SELECT * FROM daily_rollup ORDER BY metric,day"),
            spo2=rows(samples, "SELECT local_day,tz_offset_min,value FROM sample WHERE type='oura:spo2_sleep' ORDER BY local_day"),
        )

    if operation == "seed":
        with closing(open_samples()) as samples, closing(open_vault()) as vault:
            if variant == "shared":
                sync(samples, vault, {"sleep": [sleep("initial-night", "2024-03-09", "+02:00")],
                                      "daily_spo2": [spo2("outside", "2024-03-05", 96),
                                                     spo2("omitted", "2024-03-09", 97)]}, ["daily", "spo2"])
            else:
                sync(samples, vault, {"daily_activity": [{"id": "only-new", "day": "2024-03-09",
                                                        "average_met_minutes": 120}]}, ["daily"])
    if operation == "upgrade":
        with closing(open_samples()) as samples:
            migrated = snapshot(samples)
        with closing(open_samples()) as samples, closing(open_vault()) as vault:
            assert migrated == snapshot(samples)
            if variant == "shared":
                sync(samples, vault, {"sleep": [sleep("latest-night", "2024-03-10", "+09:00")],
                                      "daily_spo2": [spo2("new", "2024-03-10", 98)]}, ["daily", "spo2"])
    handler = make_handler("caduceus_trend", None)
    metric = "spo2_sleep" if variant == "shared" else "activity_average_met_minutes"
    # On a downgraded vault a supported trend also triggers the legacy rebuild.
    requested = metric if hasattr(oura, "DAY_METRICS") or variant == "shared" else "steps"
    series = json.loads(handler({"op": "series", "metric": requested, "bucket": "day",
                                 "from": "2024-03-05", "to": "2024-03-10"}))
    assert "points" in series, series
    with closing(open_samples()) as samples, closing(open_vault()) as vault:
        assert samples.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert vault.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return dict(snapshot(samples), summary={requested: [point["value"] for point in series["points"]]})


if __name__ == "__main__":
    assert sys.flags.isolated
    print(json.dumps(work(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]), sort_keys=True))
