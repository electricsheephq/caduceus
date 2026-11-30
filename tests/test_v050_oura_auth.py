import base64
import json
import os
import re
import socket
import stat
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from caduceus import tools
from caduceus.health import oura_auth as auth
from tests.test_v050_oura_sync import CollectionClient, sync


@pytest.fixture
def credentials(monkeypatch, fake_ctx):
    monkeypatch.setenv("OURA_CLIENT_SECRET", "sec-1")
    fake_ctx.config.update(oura_client_id="app-1", oura_redirect_uri="http://localhost:0/callback")
    yield fake_ctx
    auth.cancel_connect()


def response(**fields):
    return BytesIO(json.dumps(fields).encode())


def success(**fields):
    return response(**{"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600,
                       "token_type": "bearer", **fields})


def consent(link):
    parsed = urlsplit(link)
    return parsed, {k: v[0] for k, v in parse_qs(parsed.query).items()}


def redirect(params, **fields):
    query = {"code": "code-1", "state": params["state"], **fields}
    return params["redirect_uri"] + "?" + urlencode(query)


def local_get(port, path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(("127.0.0.1", port))
        client.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode())
        with HTTPResponse(client) as reply:
            reply.begin()
            return reply.status, reply.read().decode()


def test_opt_in_loopback_still_blocks_other_addresses(allow_loopback):
    with socket.socket() as client:
        with pytest.raises(AssertionError, match="only loopback"):
            client.connect(("192.0.2.1", 80))
        with pytest.raises(AssertionError, match="only loopback"):
            client.bind(("192.0.2.1", 0))


def test_consent_listener_state_pkce_and_token_permissions(allow_loopback, credentials, data_dir, capsys):
    forms = []

    def exchange(request, *, timeout):
        assert request.full_url == "https://api.ouraring.com/oauth/token"
        assert request.get_header("Content-type") == "application/x-www-form-urlencoded"
        assert timeout == 30 and request.method == "POST"
        forms.append({k: v[0] for k, v in parse_qs(request.data.decode()).items()})
        return success(scope="daily heartrate sec-1")

    parsed, params = consent(auth.start_connect(credentials, opener=exchange))
    assert (parsed.netloc, parsed.path) == ("cloud.ouraring.com", "/oauth/authorize")
    assert params["client_id"] == "app-1" and params["response_type"] == "code"
    assert params["scope"] == "daily heartrate workout spo2 heart_health stress tag session personal ring_configuration"
    assert params["code_challenge_method"] == "S256" and len(params["state"]) >= 43
    assert "client_secret" not in params
    port = urlsplit(params["redirect_uri"]).port
    assert local_get(port, "/wrong")[0] == 404
    assert local_get(port, "/callback")[0] == 400
    assert local_get(port, "/callback?" + urlencode({"state": "mismatch", "code": "code-1"}))[0] == 400
    assert forms == []
    callback = urlsplit(redirect(params))
    assert local_get(port, callback.path + "?" + callback.query)[0] == 200
    token = auth.load_token()
    assert token["access_token"] == "at-2" and token["refresh_token"] == "rt-2"
    assert token["expires_at"] == token["obtained_at"] + 3600 and token["token_type"] == "bearer"
    assert {key: forms[0][key] for key in ("grant_type", "client_id", "client_secret", "code", "redirect_uri")} == {
        "grant_type": "authorization_code", "client_id": "app-1", "client_secret": "sec-1",
        "code": "code-1", "redirect_uri": params["redirect_uri"],
    }
    digest = sha256(forms[0]["code_verifier"].encode()).digest()
    assert params["code_challenge"] == base64.urlsafe_b64encode(digest).decode().rstrip("=")
    folder = data_dir / "oura"
    if os.name == "posix":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE((folder / "token.json").stat().st_mode) == 0o600
    status = auth.status()
    assert status["connected"] and status["scopes"] == ["daily", "heartrate"]
    assert not capsys.readouterr().err
    with pytest.raises(OSError):
        local_get(port, "/callback")


def test_busy_port_and_pending_replacement(allow_loopback, credentials):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        credentials.config["oura_redirect_uri"] = f"http://localhost:{busy.getsockname()[1]}/callback"
        with pytest.raises(auth.OuraAuthError, match="callback port"):
            auth.start_connect(credentials)
    credentials.config["oura_redirect_uri"] = "http://localhost:0/callback"
    _, old = consent(auth.start_connect(credentials))
    old_listener = auth._listener
    credentials.config["oura_redirect_uri"] = old["redirect_uri"]
    _, new = consent(auth.start_connect(credentials, opener=lambda *args, **kw: success()))
    assert not old_listener.is_alive()
    assert old["state"] != new["state"]
    assert old["redirect_uri"] == new["redirect_uri"]
    with pytest.raises(auth.OuraAuthError, match="state does not match"):
        auth.finish_connect(redirect(old))
    with pytest.raises(auth.OuraAuthError, match="full Oura redirect"):
        auth.finish_connect(redirect(new).replace("/callback", "/wrong"))
    assert auth.finish_connect(redirect(new)) == auth.CONNECTED
    with pytest.raises(auth.OuraAuthError, match="No Oura connection is pending"):
        auth.finish_connect(redirect(new))


def test_listener_expires(allow_loopback, credentials, monkeypatch):
    monkeypatch.setattr(auth, "_CONNECT_SECONDS", 0.25)
    accepted = threading.Event()
    get_request = auth._Loopback.get_request

    def notice_accept(server):
        result = get_request(server)
        accepted.set()
        return result

    monkeypatch.setattr(auth._Loopback, "get_request", notice_accept)
    _, params = consent(auth.start_connect(credentials))
    port = urlsplit(params["redirect_uri"]).port
    pending = auth._pending
    with socket.socket() as idle:
        idle.connect(("127.0.0.1", port))
        assert accepted.wait(1)
        assert pending.stopped.wait(1)  # the accepted socket's read timeout is longer
        with auth._CONNECT_LOCK:
            assert auth._pending is None
        with pytest.raises(OSError):
            local_get(port, "/callback")


def test_keychain_fallback_uses_only_injected_runner(allow_loopback, credentials, monkeypatch):
    monkeypatch.setattr(auth.sys, "platform", "darwin")
    monkeypatch.delenv("OURA_CLIENT_SECRET")
    credentials.config.update(oura_client_id="", oura_keychain_service="synthetic-service", oura_scopes=["daily"])
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv[3])
        assert argv == ["/usr/bin/security", "find-generic-password", "-s", argv[3], "-w"]
        assert kwargs == {"capture_output": True, "timeout": 10, "check": False}
        value = b"app-2\n" if argv[3] == "OURA_CLIENT_ID" else b"sec-2\n"
        return SimpleNamespace(returncode=0, stdout=value, stderr=b"unused")

    _, params = consent(auth.start_connect(credentials, runner=runner))
    assert (params["client_id"], params["scope"]) == ("app-2", "daily")
    assert calls == ["OURA_CLIENT_ID", "synthetic-service"]
    calls.clear()
    monkeypatch.setenv("OURA_CLIENT_ID", "app-3")
    monkeypatch.setenv("OURA_CLIENT_SECRET", "sec-3")
    _, params = consent(auth.start_connect(credentials, runner=runner))
    assert params["client_id"] == "app-3" and not calls


def saved(**fields):
    return {"access_token": "at-1", "refresh_token": "rt-1", "expires_at": 0, "scope": "daily", **fields}


def exchange_scopes(credentials, **fields):
    _, params = consent(auth.start_connect(credentials, opener=lambda *args, **kw: success(**fields)))
    assert auth.finish_connect(redirect(params)) == auth.CONNECTED
    return auth.status()["scopes"]


def test_oura_scope_exchange_reads_provider_prefix(allow_loopback, credentials, data_dir):
    scopes = exchange_scopes(
        credentials, id_token="synthetic-id",
        scope="extapi:daily extapi:heartrate extapi:workout extapi:spo2 extapi:heart_health extapi:stress",
    )
    assert scopes == ["daily", "heartrate", "workout", "spo2", "heart_health", "stress"]
    stored = json.loads((data_dir / "oura" / "token.json").read_text())
    assert set(stored) == {"access_token", "refresh_token", "expires_at", "scope", "token_type", "obtained_at"}


@pytest.mark.parametrize("fields", [{}, {"scope": None}, {"scope": ""}], ids=["missing", "null", "empty"])
def test_oura_scope_exchange_defaults_to_requested(allow_loopback, credentials, fields):
    credentials.config["oura_scopes"] = ["daily", "stress"]
    assert exchange_scopes(credentials, **fields) == ["daily", "stress"]


def test_oura_scope_exchange_limits_sync_to_daily(allow_loopback, credentials, samples, vault):
    scopes = exchange_scopes(credentials, scope="extapi:daily")
    client = CollectionClient()
    result = sync(client, samples, vault, scopes=scopes)
    assert scopes == ["daily"]
    assert result.status == "succeeded"
    assert [collection for collection, _, _ in client.calls] == [
        "sleep", "daily_sleep", "daily_readiness", "daily_activity", "rest_mode_period", "sleep_time",
    ]
    assert result.warnings == [
        "Oura collections daily_stress, daily_resilience, daily_spo2, daily_cardiovascular_age, vO2_max, workout, heartrate, "
        "enhanced_tag, tag, session, ring_battery_level, ring_configuration, personal_info "
        "were not approved on Oura's consent page; run /caduceus oura connect again to approve it.",
        "Oura deletions were skipped because the account could not be checked.",
    ]


@pytest.mark.parametrize("requested, expected", [(["daily", "weird"], ["weird"]), (["daily"], [])],
                         ids=["requested", "unrequested"])
def test_oura_scope_exchange_rejects_other_prefixes(allow_loopback, credentials, requested, expected):
    credentials.config["oura_scopes"] = requested
    assert exchange_scopes(credentials, scope="other:daily weird") == expected


@pytest.mark.parametrize("fields, expected", [({"scope": "extapi:stress"}, ["stress"]), ({}, ["daily", "stress"])],
                         ids=["provider-scope", "missing-scope"])
def test_oura_scope_refresh_recovers_empty_store(credentials, data_dir, fields, expected):
    credentials.config["oura_scopes"] = ["daily", "stress"]
    auth.save_token(saved(scope=""))
    assert auth.access_token(credentials, opener=lambda *args, **kw: success(**fields)) == "at-2"
    assert auth.load_token()["scope"] == " ".join(expected)
    assert auth.status()["scopes"] == expected


def test_token_write_fsyncs_then_replaces_and_keeps_old_on_failure(monkeypatch, data_dir):
    auth.save_token(saved())
    events = []
    sync, replace = os.fsync, os.replace

    def traced_sync(fd):
        events.append("fsync")
        sync(fd)

    def traced_replace(src, dest):
        events.append("replace")
        assert src.parent == dest.parent and src != dest
        assert json.loads(src.read_text())["access_token"] == "at-2"
        assert json.loads(dest.read_text())["access_token"] == "at-1"
        replace(src, dest)

    monkeypatch.setattr(auth.os, "fsync", traced_sync)
    monkeypatch.setattr(auth.os, "replace", traced_replace)
    auth.save_token(saved(access_token="at-2"))
    assert events == ["fsync", "replace"]

    def fail(*args):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(auth.os, "replace", fail)
    with pytest.raises(auth.OuraAuthError, match="could not save"):
        auth.save_token(saved(access_token="at-3"))
    assert auth.load_token()["access_token"] == "at-2"
    assert sorted(p.name for p in (data_dir / "oura").iterdir()) == ["token.json"]


def test_two_refreshers_share_one_post_and_keep_omitted_refresh_token(credentials, data_dir):
    auth.save_token(saved())
    entered = threading.Event()
    release = threading.Event()
    callers = threading.Barrier(3)
    forms = []

    def exchange(request, **kwargs):
        forms.append(parse_qs(request.data.decode()))
        assert auth._TOKEN_LOCK.locked()
        if auth.fcntl is not None:
            with (data_dir / "oura" / "token.lock").open("rb") as other:
                with pytest.raises(BlockingIOError):
                    auth.fcntl.flock(other, auth.fcntl.LOCK_EX | auth.fcntl.LOCK_NB)
        entered.set()
        assert release.wait(3)
        return response(**{"access_token": "at-2", "expires_in": 3600})

    def refresh():
        callers.wait(timeout=3)
        return auth.access_token(credentials, opener=exchange)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(refresh) for _ in range(2)]
        callers.wait(timeout=3)
        assert entered.wait(3)
        release.set()
        assert [future.result(timeout=3) for future in futures] == ["at-2", "at-2"]
    assert forms == [{"client_id": ["app-1"], "client_secret": ["sec-1"], "grant_type": ["refresh_token"],
                      "refresh_token": ["rt-1"]}]
    assert auth.load_token()["refresh_token"] == "rt-1"


@pytest.mark.parametrize("newer", [False, True])
def test_invalid_grant_does_not_replace_newer_refresh_token(credentials, newer):
    auth.save_token(saved())

    def exchange(request, **kwargs):
        if newer:
            updated = {"access_token": "at-2", "refresh_token": "rt-2", "expires_at": int(time.time()) + 3600}
            auth.save_token(saved(**updated))
        raise HTTPError(request.full_url, 400, "invalid", {}, response(error="invalid_grant"))

    if newer:
        assert auth.access_token(credentials, opener=exchange) == "at-2"
        assert not auth.status()["needs_reconnect"]
    else:
        with pytest.raises(auth.OuraReconnect, match="connected again"):
            auth.access_token(credentials, opener=exchange)
        assert auth.status()["needs_reconnect"]


def test_oauth_error_does_not_echo_secrets(allow_loopback, credentials, caplog, capsys):
    def exchange(request, **kwargs):
        raise HTTPError(request.full_url, 400, "sec-1", {}, response(error="denied", detail="sec-1 code-1"))

    _, params = consent(auth.start_connect(credentials, opener=exchange))
    result = tools.command(credentials, "oura finish " + redirect(params))
    assert "did not issue a usable token" in result
    output = result + caplog.text + capsys.readouterr().err
    for private in ("sec-1", "code-1", params["state"]):
        assert private not in output
    assert auth.load_token() is None


def test_tracked_python_files_pass_install_scanner():
    root = Path(__file__).resolve().parents[1]
    tracked = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py"], cwd=root)
    pattern = re.compile(r"(token|secret|api_key)\s*=\s*.{20,}")
    matches = []
    for name in tracked.split(b"\0"):
        if name:
            path = os.fsdecode(name)
            for line_no, line in enumerate((root / path).read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    matches.append(f"{path}:{line_no}")
    assert not matches, "Hermes install scanner matches at " + ", ".join(matches)


@pytest.mark.parametrize("failure_point", ["lock", "replace"])
def test_finish_connect_reports_local_file_error(allow_loopback, credentials, monkeypatch, failure_point):
    _, params = consent(auth.start_connect(credentials, opener=lambda *args, **kwargs: success()))

    def fail(*args):
        raise OSError("synthetic file error")

    with monkeypatch.context() as patch:
        if failure_point == "lock":
            patch.setattr(auth, "_private_folder", fail)
        else:
            patch.setattr(auth.os, "replace", fail)
        result = tools.command(credentials, "oura finish " + redirect(params))
    assert result == "Caduceus could not save the Oura connection on this machine. Run /caduceus oura connect again."
    assert auth.load_token() is None


def test_finish_connect_creates_missing_data_parents(allow_loopback, credentials, data_dir, monkeypatch):
    root = data_dir / "plugin-data" / "caduceus"
    monkeypatch.setattr(auth, "data_dir", lambda: root)
    _, params = consent(auth.start_connect(credentials, opener=lambda *args, **kwargs: success()))
    assert auth.finish_connect(redirect(params)) == auth.CONNECTED
    assert (root / "oura" / "token.json").is_file()
