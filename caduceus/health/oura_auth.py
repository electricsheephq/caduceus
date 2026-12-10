"""Oura OAuth credentials, PKCE callbacks and the per-profile token store."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..core import jobs
from ..core.paths import data_dir

try:
    import fcntl
except ImportError:  # Windows still serializes refresh in this process.
    fcntl = None

DEFAULTS = {
    "oura_client_id": "",
    "oura_client_id_keychain_service": "OURA_CLIENT_ID",
    "oura_keychain_service": "OURA_CLIENT_SECRET",
    "oura_authorize_url": "https://cloud.ouraring.com/oauth/authorize",
    "oura_token_url": "https://api.ouraring.com/oauth/token",
    "oura_redirect_uri": "http://localhost:8765/callback",
    "oura_scopes": "daily heartrate workout spo2 heart_health stress tag session personal ring_configuration".split(),
    "oura_backfill_days": 365,
}
CONNECT_FIRST = "Oura is not connected. Run /caduceus oura connect."
RECONNECT = "Oura needs to be connected again. Run /caduceus oura connect."
CONNECTED = "Caduceus is connected to Oura. You can close this tab."
DISCONNECTED = "Oura is disconnected. You can also remove access in your Oura account's app settings."
_NO_PENDING = "No Oura connection is pending. Run /caduceus oura connect."
_TOKEN_ERROR = "Oura did not issue a usable token. Check the Oura app settings and try again."
_SAVE_ERROR = "Caduceus could not save the Oura connection on this machine. Run /caduceus oura connect again."
_SCOPE_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_MAX_TOKEN_REPLY = 64 * 1024
_CONNECT_SECONDS = 600
_TOKEN_LOCK = threading.Lock()
_CONNECT_LOCK = threading.Lock()
_CONNECT_START_LOCK = threading.Lock()
_pending = None
_listener = None


class OuraAuthError(Exception):
    pass


class OuraReconnect(OuraAuthError):
    pass


class OuraCredentialsError(OuraAuthError):
    pass


class _InvalidGrant(OuraAuthError):
    pass


def _config(ctx, key):
    value = ctx.get_config(key, None)
    return DEFAULTS[key] if value is None else value


def _keychain(service, runner):
    if sys.platform != "darwin":
        return ""
    try:
        result = runner(["/usr/bin/security", "find-generic-password", "-s", service, "-w"],
                        capture_output=True, timeout=10, check=False)
        return result.stdout.decode().rstrip("\r\n") if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""


_SAME_ITEM = ("The Oura client ID and client secret must come from different places. Check the Keychain items that "
              "oura_client_id_keychain_service and oura_keychain_service name.")
_SCOPE_ERROR = ("Hermes could not read the Oura credentials for this profile here. "
                "Run the Oura step again from a conversation in this profile.")


def _secret(name):
    """A credential from Hermes's profile-scoped secret reader (the profile's .env or process env)."""
    try:
        from agent.secret_scope import get_secret
    except ImportError:  # not running inside Hermes
        return ""
    try:
        value = get_secret(name)
    except Exception:  # e.g. no profile scope while multiplexing: never substitute another store's value
        raise OuraCredentialsError(_SCOPE_ERROR) from None
    return value if isinstance(value, str) else ""


def _credentials(ctx, runner):
    runner = runner or subprocess.run
    # A Keychain item named in the settings is a read-only fallback. The secret goes only to Oura's token endpoint;
    # the client ID is public and also appears in the consent link.
    client_id = _config(ctx, "oura_client_id") or _secret("OURA_CLIENT_ID")
    if not client_id:
        id_service = _config(ctx, "oura_client_id_keychain_service")
        if id_service == _config(ctx, "oura_keychain_service"):  # never read the secret's item as the public ID
            raise OuraCredentialsError(_SAME_ITEM)
        client_id = _keychain(id_service, runner)
    secret_value = _secret("OURA_CLIENT_SECRET") or _keychain(_config(ctx, "oura_keychain_service"), runner)
    if not secret_value:
        raise OuraCredentialsError("The Oura client secret could not be read (OURA_CLIENT_SECRET or the macOS Keychain)")
    if not isinstance(client_id, str) or not client_id:
        raise OuraCredentialsError("Set the Oura client ID in Caduceus settings, as the OURA_CLIENT_ID secret in Hermes "
                                   "or in the macOS Keychain.")
    if client_id == secret_value:  # the client ID goes into the consent link shown in chat: never the secret
        raise OuraCredentialsError(_SAME_ITEM)
    return {"client_id": client_id, "client_secret": secret_value}


def _folder(root=None):
    return (data_dir() if root is None else root) / "oura"


def _private_folder(root):
    folder = _folder(root)
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    return folder


def load_token(*, root=None):
    try:
        stored = json.loads((_folder(root) / "token.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return stored if isinstance(stored, dict) and _usable_string(stored.get("access_token")) else None


def save_token(token, *, root=None):
    try:
        folder = _private_folder(root)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as handle:
            part = Path(handle.name)
            try:
                json.dump(token, handle, allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
                handle.close()
                os.replace(part, folder / "token.json")
            finally:
                part.unlink(missing_ok=True)
    except (OSError, ValueError):
        raise OuraAuthError(_SAVE_ERROR) from None


@contextmanager
def _locked_token(root):
    with _TOKEN_LOCK:
        lock = _private_folder(root) / "token.lock"
        while True:
            with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "rb") as handle:
                if fcntl is None:
                    yield lock
                    return
                fcntl.flock(handle, fcntl.LOCK_EX)
                # Disconnect may unlink the lock while another process waits on its old inode.
                try:
                    current = lock.stat()
                except FileNotFoundError:
                    continue
                if os.path.samestat(os.fstat(handle.fileno()), current):
                    yield lock
                    return


def cancel_connect():
    """For erase: close this profile's pending listener before removing its token files."""
    root = data_dir()
    with _CONNECT_LOCK:
        if _pending is not None and _pending.root == root:
            _clear_pending()


def delete_token():
    root = data_dir()
    with jobs.preparing(), _CONNECT_LOCK:
        if _pending is not None and _pending.root == root:
            _clear_pending()
        try:
            if _folder(root).exists():
                with _locked_token(root) as lock:
                    (_folder(root) / "token.json").unlink(missing_ok=True)
                    if fcntl is not None:
                        lock.unlink(missing_ok=True)
                if fcntl is None:
                    lock.unlink(missing_ok=True)
        except OSError:
            raise OuraAuthError("Could not remove the local Oura connection.") from None
    return DISCONNECTED


def _seconds(value):
    try:
        return int(value) if type(value) in (int, float) and math.isfinite(value) else 0
    except OverflowError:
        return 0


def _scopes(value, *, granted=False):
    if isinstance(value, str):
        value = value.split()
    if not isinstance(value, list):
        return []
    names = (item for item in value if isinstance(item, str))
    if granted:
        names = (name.removeprefix("extapi:") for name in names)
    return list(dict.fromkeys(name for name in names if _SCOPE_NAME.fullmatch(name)))


def status():
    token = load_token()
    if token is None:
        return {"connected": False, "scopes": [], "expires_in_s": None, "needs_reconnect": False}
    expires = max(0, _seconds(token.get("expires_at")) - int(time.time()))
    secrets_in_store = (token.get("access_token"), token.get("refresh_token"))
    return {"connected": True, "scopes": [s for s in _scopes(token.get("scope")) if s not in secrets_in_store],
            "expires_in_s": expires, "needs_reconnect": token.get("needs_reconnect") is True}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_request(request, *, timeout):
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def _endpoint(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname and not parts.username and
                parts.password is None and not parts.fragment):
            return parts
    except (ValueError, TypeError, AttributeError):
        pass
    raise OuraAuthError("Oura authorize and token endpoints must be HTTPS URLs.")


def _token_endpoint(url):
    """The client secret and refresh tokens go only to an HTTPS endpoint on Oura's own domain."""
    parts = _endpoint(url)
    host = parts.hostname.lower().rstrip(".")
    if host != "ouraring.com" and not host.endswith(".ouraring.com"):
        raise OuraAuthError("The Oura token endpoint must be an HTTPS address on ouraring.com.")
    return parts


def _usable_string(value):
    return isinstance(value, str) and bool(value) and all("!" <= char <= "~" for char in value)


def _token_reply(response):
    body = response.read(_MAX_TOKEN_REPLY + 1)
    if len(body) > _MAX_TOKEN_REPLY:
        raise OuraAuthError(_TOKEN_ERROR)
    return json.loads(body)


def _post(url, form, opener, *, refresh=None, scopes=()):
    _token_endpoint(url)
    try:
        request = Request(url, data=urlencode(form).encode(), method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
        try:
            with (opener or open_request)(request, timeout=30) as response:
                reply = _token_reply(response)
        except HTTPError as exc:
            with exc:
                reply = _token_reply(exc) if exc.code == 400 else None
            if isinstance(reply, dict) and reply.get("error") == "invalid_grant":
                raise _InvalidGrant(_TOKEN_ERROR)
            raise OuraAuthError(_TOKEN_ERROR)
        if not isinstance(reply, dict):
            raise OuraAuthError(_TOKEN_ERROR)
        if reply.get("error") == "invalid_grant":
            raise _InvalidGrant(_TOKEN_ERROR)
        access = reply.get("access_token")
        refresh = reply.get("refresh_token", refresh)
        seconds = _seconds(reply.get("expires_in"))
        kind = reply.get("token_type", "Bearer")
        if (not _usable_string(access) or not _usable_string(refresh) or seconds <= 0 or
                not isinstance(kind, str) or kind.lower() != "bearer"):
            raise OuraAuthError(_TOKEN_ERROR)
    except (ValueError, OSError, HTTPException, RecursionError):
        raise OuraAuthError(_TOKEN_ERROR) from None
    now = int(time.time())
    scope = reply.get("scope")
    granted = scopes if scope is None or scope == "" else _scopes(scope, granted=True)
    private = {access, refresh, form.get("client_secret"), form.get("code"), form.get("code_verifier")}
    return {"access_token": access, "refresh_token": refresh, "expires_at": now + seconds,
            "scope": " ".join(s for s in granted if s in scopes and s not in private),
            "token_type": kind, "obtained_at": now}


def access_token(ctx, *, rejected=None, opener=None, runner=None):
    root = data_dir()
    if load_token(root=root) is None:
        raise OuraReconnect(CONNECT_FIRST)
    try:
        with _locked_token(root):
            stored = load_token(root=root)
            if stored is None or stored.get("needs_reconnect") is True:
                raise OuraReconnect(RECONNECT)
            access, refresh = stored["access_token"], stored.get("refresh_token")
            if access != rejected and _seconds(stored.get("expires_at")) > time.time() + 60:
                return access
            if not _usable_string(refresh):
                raise OuraReconnect(RECONNECT)
            form = {**_credentials(ctx, runner), "grant_type": "refresh_token", "refresh_token": refresh}
            scopes = _scopes(stored.get("scope")) or _scopes(_config(ctx, "oura_scopes"))
            try:
                updated = _post(_config(ctx, "oura_token_url"), form, opener, refresh=refresh, scopes=scopes)
            except _InvalidGrant:
                latest = load_token(root=root)
                if latest is not None and latest.get("refresh_token") != refresh:
                    return latest["access_token"]  # the newer connection won; never overwrite it
                if latest is not None:
                    save_token({**latest, "needs_reconnect": True}, root=root)
                raise OuraReconnect(RECONNECT) from None
            save_token(updated, root=root)
            return updated["access_token"]
    except OSError:
        raise OuraAuthError("Could not read or update the local Oura connection.") from None


class _Loopback(HTTPServer):
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False

    def server_bind(self):
        TCPServer.server_bind(self)  # HTTPServer's reverse DNS lookup is unnecessary on loopback.
        self.server_name, self.server_port = self.server_address[:2]

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(2)
        return client, address

    def handle_error(self, request, client_address):
        pass  # callback failures must not write request data or chained exceptions to stderr


class _Loopback6(_Loopback):
    address_family = socket.AF_INET6


@dataclass(repr=False)
class _Pending:
    root: Path
    redirect: str
    token_url: str
    credentials: dict
    scopes: list
    state: str
    verifier: str
    opener: object
    expires: float
    servers: list = field(default_factory=list)
    stopped: threading.Event = field(default_factory=threading.Event)
    timer: threading.Timer | None = None


def _clear_pending():
    global _pending
    old, _pending = _pending, None
    if old is not None:
        old.stopped.set()
        if old.timer is not None:
            old.timer.cancel()
        for server in old.servers:
            server.server_close()


@contextmanager
def _replacing_listener():
    with jobs.preparing(), _CONNECT_START_LOCK:
        with _CONNECT_LOCK:
            _clear_pending()
        # A callback or the listener's cleanup can need _CONNECT_LOCK while it exits.
        if _listener is not None:
            _listener.join(timeout=2)
            if _listener.is_alive():
                raise OuraAuthError("The previous Oura callback is still closing. Run /caduceus oura connect again.")
        with _CONNECT_LOCK:
            yield


def _complete(pending, query):
    values = parse_qs(query, max_num_fields=32)
    received = values.get("state", [])
    if len(received) != 1 or not secrets.compare_digest(received[0].encode(), pending.state.encode()):
        raise OuraAuthError("Oura connection state does not match. Use the consent link for the current connection.")
    _clear_pending()  # consume the matching state even when the user denied approval or exchange fails
    codes = values.get("code", [])
    if len(codes) != 1 or "error" in values:
        raise OuraAuthError("Oura did not grant access. Start the connection again to approve access.")
    form = {**pending.credentials, "grant_type": "authorization_code", "code": codes[0],
            "redirect_uri": pending.redirect, "code_verifier": pending.verifier}
    pending.root.mkdir(parents=True, exist_ok=True)
    with _locked_token(pending.root):
        issued = _post(pending.token_url, form, pending.opener, scopes=pending.scopes)
        save_token(issued, root=pending.root)
    return CONNECTED


class _Callback(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # the request target contains the authorization code and state

    def do_GET(self):
        pending = self.server.pending
        try:
            url = urlsplit(self.path)
            if url.path != urlsplit(pending.redirect).path or url.netloc or url.scheme:
                status_code, message = 404, "This is not the Oura callback path."
            else:
                with jobs.preparing(), _CONNECT_LOCK:
                    if pending is not _pending or time.monotonic() >= pending.expires:
                        raise OuraAuthError(_NO_PENDING)
                    message = _complete(pending, url.query)
                status_code = 200
        except OuraAuthError as exc:
            status_code, message = 400, str(exc)
        except (OSError, ValueError):
            status_code, message = 400, "Could not finish the Oura connection."
        body = f"<!doctype html><meta charset=utf-8><title>Caduceus</title><p>{message}</p>".encode()
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _expire(pending):
    with _CONNECT_LOCK:
        if _pending is pending:
            _clear_pending()


def _listen(pending):
    try:
        while not pending.stopped.is_set() and time.monotonic() < pending.expires:
            ready, _, _ = select.select(pending.servers, [], [], 0.25)
            for server in ready:
                if not pending.stopped.is_set():
                    server.handle_request()
    except (ValueError, OSError):
        pass  # a replacement or disconnect can close the listening sockets during select
    finally:
        _expire(pending)


def _redirect(url):
    try:
        parts = urlsplit(url)
        if (parts.scheme == "http" and parts.netloc.lower() in {
            host + (f":{parts.port}" if parts.port is not None else "")
            for host in ("localhost", "127.0.0.1", "[::1]")
        } and parts.path.startswith("/") and not parts.query and not parts.fragment):
            return parts
    except (ValueError, TypeError, AttributeError):
        pass
    raise OuraAuthError("Set the Oura redirect URI to an HTTP loopback address with a callback path.")


def start_connect(ctx, *, opener=None, runner=None) -> str:
    global _pending, _listener
    credentials = _credentials(ctx, runner)
    redirect = _redirect(_config(ctx, "oura_redirect_uri"))
    authorize = _endpoint(_config(ctx, "oura_authorize_url"))
    token_url = _config(ctx, "oura_token_url")
    _token_endpoint(token_url)
    scopes = _scopes(_config(ctx, "oura_scopes"))
    if not scopes:
        raise OuraAuthError("Set oura_scopes to a list of Oura permission names.")
    with _replacing_listener():
        try:
            primary = _Loopback(("127.0.0.1", 80 if redirect.port is None else redirect.port), _Callback)
        except OSError:
            raise OuraAuthError("Could not open the Oura callback port. Check whether another app is using it.") from None
        port = primary.server_port
        if redirect.port == 0:
            redirect = redirect._replace(netloc=f"{redirect.netloc.rsplit(':', 1)[0]}:{port}")
        pending = _Pending(data_dir(), redirect.geturl(), token_url, credentials, scopes, secrets.token_urlsafe(32),
                           secrets.token_urlsafe(64), opener, time.monotonic() + _CONNECT_SECONDS, [primary])
        try:
            pending.servers.append(_Loopback6(("::1", port), _Callback))
        except OSError:
            pass  # IPv4 is required; IPv6 is best effort.
        for server in pending.servers:
            server.pending = pending
            server.timeout = 0.25
        _pending = pending
        # Close the listening sockets at the deadline even if a connected client hasn't sent a full request.
        pending.timer = threading.Timer(max(0, pending.expires - time.monotonic()), _expire, args=(pending,))
        pending.timer.daemon = True
        pending.timer.start()
        listener = threading.Thread(target=_listen, args=(pending,), daemon=True, name="caduceus-oura-callback")
        listener.start()
        _listener = listener
        challenge = base64.urlsafe_b64encode(hashlib.sha256(pending.verifier.encode()).digest()).decode().rstrip("=")
        query = urlencode({"response_type": "code", "client_id": credentials["client_id"],
                           "redirect_uri": pending.redirect, "scope": " ".join(scopes), "state": pending.state,
                           "code_challenge": challenge, "code_challenge_method": "S256"})
        return authorize._replace(query="&".join(filter(None, (authorize.query, query)))).geturl()


def finish_connect(url):
    with jobs.preparing(), _CONNECT_LOCK:
        pending = _pending
        try:
            if pending is None or pending.root != data_dir() or time.monotonic() >= pending.expires:
                raise OuraAuthError(_NO_PENDING)
            reply = urlsplit(url)
            if reply._replace(query="").geturl() == pending.redirect:
                return _complete(pending, reply.query)
        except OSError:
            raise OuraAuthError(_SAVE_ERROR) from None
        except (TypeError, ValueError):
            pass
        raise OuraAuthError("Give the full Oura redirect address from the browser's address bar.")
