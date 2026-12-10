"""0.8.1: Oura credentials through Hermes's secret reader, and Conduit through the public plugin API."""
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from caduceus import ops
from caduceus.health import conduit
from caduceus.health import oura_auth as auth
from caduceus.tools import ToolError

ROOT = Path(__file__).resolve().parents[1]


def keychain(values, calls):
    def runner(argv, **kwargs):
        calls.append(argv[3])
        value = values.get(argv[3])
        return SimpleNamespace(returncode=0 if value else 44, stdout=(value or "").encode() + b"\n", stderr=b"")

    return runner


@pytest.fixture
def darwin(monkeypatch):
    monkeypatch.setattr(auth.sys, "platform", "darwin")


def test_credentials_come_from_get_secret(fake_ctx, hermes_secret_scope, monkeypatch):
    names = {"OURA_CLIENT_ID": "app-s", "OURA_CLIENT_SECRET": "sec-s"}
    monkeypatch.setattr(hermes_secret_scope, "get_secret", lambda name, default=None: names.get(name, default))
    calls = []
    assert auth._credentials(fake_ctx, keychain({}, calls)) == {"client_id": "app-s", "client_secret": "sec-s"}
    assert calls == []


def test_process_env_is_read_only_through_get_secret(fake_ctx, hermes_secret_scope, monkeypatch, darwin):
    monkeypatch.setenv("OURA_CLIENT_ID", "app-env")
    monkeypatch.setenv("OURA_CLIENT_SECRET", "sec-env")
    asked = []

    def scoped(name, default=None):  # a profile scope that does not hold these names
        asked.append(name)
        return default

    monkeypatch.setattr(hermes_secret_scope, "get_secret", scoped)
    calls = []
    found = auth._credentials(fake_ctx, keychain({"OURA_CLIENT_ID": "app-k", "OURA_CLIENT_SECRET": "sec-k"}, calls))
    assert found == {"client_id": "app-k", "client_secret": "sec-k"}
    assert asked == ["OURA_CLIENT_ID", "OURA_CLIENT_SECRET"]
    assert calls == ["OURA_CLIENT_ID", "OURA_CLIENT_SECRET"]


def test_unscoped_read_is_an_error_not_a_keychain_substitute(fake_ctx, hermes_secret_scope, monkeypatch, darwin):
    class UnscopedSecretError(RuntimeError):
        pass

    def refuse(name, default=None):
        raise UnscopedSecretError(f"synthetic detail for {name}")

    monkeypatch.setattr(hermes_secret_scope, "get_secret", refuse)
    fake_ctx.config["oura_client_id"] = "app-1"
    calls = []
    with pytest.raises(auth.OuraCredentialsError) as caught:
        auth._credentials(fake_ctx, keychain({"OURA_CLIENT_SECRET": "sec-k"}, calls))
    assert str(caught.value) == auth._SCOPE_ERROR and caught.value.__cause__ is None
    assert calls == []


@pytest.mark.parametrize("url", ["https://token.example/oauth/token", "https://ouraring.com.example/t",
                                 "https://evilouraring.com/t", "http://api.ouraring.com/oauth/token"])
def test_secret_bearing_requests_go_only_to_oura(url):
    sent = []
    with pytest.raises(auth.OuraAuthError):
        auth._post(url, {"client_secret": "sec-1"}, lambda request, **kw: sent.append(request))
    assert sent == []


@pytest.mark.parametrize("url", ["https://api.ouraring.com/oauth/token", "https://cloud.ouraring.com/oauth/token",
                                 "https://API.OURARING.COM./oauth/token"])
def test_oura_token_hosts_pass(url):
    assert auth._token_endpoint(url).scheme == "https"


def test_outside_hermes_no_env_is_read(fake_ctx, monkeypatch):
    monkeypatch.setitem(sys.modules, "agent.secret_scope", None)  # the import fails
    monkeypatch.setenv("OURA_CLIENT_SECRET", "sec-env")
    fake_ctx.config["oura_client_id"] = "app-1"
    assert auth._secret("OURA_CLIENT_SECRET") == ""
    with pytest.raises(auth.OuraCredentialsError):
        auth._credentials(fake_ctx, keychain({}, []))


def test_client_id_keychain_service_is_a_setting(fake_ctx, darwin):
    fake_ctx.config.update(oura_client_id_keychain_service="synthetic-id", oura_keychain_service="synthetic-secret")
    calls = []
    found = auth._credentials(fake_ctx, keychain({"synthetic-id": "app-k", "synthetic-secret": "sec-k"}, calls))
    assert found == {"client_id": "app-k", "client_secret": "sec-k"}
    assert calls == ["synthetic-id", "synthetic-secret"]
    assert auth.DEFAULTS["oura_client_id_keychain_service"] == "OURA_CLIENT_ID"


def test_sources_hold_no_bare_env_credential_read_or_private_registry_import():
    package = ROOT / "caduceus"
    for path in package.rglob("*.py"):
        text = path.read_text()
        assert "tools.registry" not in text and not re.search(r"^\s*from tools\b", text, re.M), path
        assert not re.search(r"environ[^\n]*OURA_", text), path


def test_manifest_declares_both_oura_names_as_optional_secrets():
    manifest = (ROOT / "plugin.yaml").read_text()
    head = manifest.split("\nconfig_schema:\n", 1)[0]
    block = head.split("\noptional_env:\n", 1)[1]
    entries = re.findall(r"- name: (\w+)\n(?:    .*\n)*?    secret: true", block + "\n")
    assert entries == ["OURA_CLIENT_ID", "OURA_CLIENT_SECRET"]
    assert "requires_env" not in head  # optional: an install never prompts for Oura


def test_conduit_dispatch_goes_through_ctx_with_session(fake_ctx):
    seen = []

    def handler(args, **kwargs):
        seen.append((args, kwargs))
        return json.dumps({"ok": True, "devices": []})

    fake_ctx.tool_handlers["conduit_health"] = handler
    assert conduit.dispatch_conduit({"action": "overview"}, session_id="s-1", ctx=fake_ctx) == {"ok": True, "devices": []}
    assert seen == [({"action": "overview"}, {"session_id": "s-1"})]


def test_conduit_failures_stay_quiet(fake_ctx):
    def boom(args, **kwargs):
        raise RuntimeError("synthetic private text")

    fake_ctx.tool_handlers["conduit_health"] = boom
    assert conduit.dispatch_conduit({"action": "overview"}, ctx=fake_ctx) is None
    fake_ctx.tool_handlers["conduit_health"] = lambda args, **kw: "not json"
    assert conduit.dispatch_conduit({"action": "overview"}, ctx=fake_ctx) is None
    fake_ctx.tool_handlers["conduit_health"] = lambda args, **kw: json.dumps(["list"])
    assert conduit.dispatch_conduit({"action": "overview"}, ctx=fake_ctx) is None

    class NoProbe:
        def has_plugin(self, plugin_id):
            raise AttributeError("older host")

    assert conduit.conduit_available(NoProbe()) is False
    assert conduit.conduit_available() is False and conduit.dispatch_conduit({"action": "overview"}) is None  # unbound


def test_frozen_sync_entry_reaches_conduit_through_the_bound_ctx(fake_ctx):
    fake_ctx.plugins.add(conduit.CONDUIT_PLUGIN)
    fake_ctx.tool_handlers["conduit_health"] = lambda args, **kw: json.dumps({"ok": True, "devices": []})
    bound = conduit.bind_context(fake_ctx)
    try:
        assert conduit.conduit_available() is True
        assert conduit.dispatch_conduit({"action": "overview"}) == {"ok": True, "devices": []}
    finally:
        conduit.unbind_context(bound)
    assert conduit.conduit_available() is False


def test_only_hermes_exact_missing_tool_reply_means_missing(fake_ctx):
    for reply in ({"error": "Unknown tool: something_else"}, {"error": "Unknown tool: conduit_health", "hint": "x"},
                  {"ok": False, "error": "Unknown tool: conduit_health"}):
        fake_ctx.tool_handlers["conduit_health"] = lambda args, reply=reply, **kw: json.dumps(reply)
        assert conduit.dispatch_conduit({"action": "overview"}, ctx=fake_ctx) == reply


def test_loaded_plugin_without_its_tool_reads_as_missing(fake_ctx):
    fake_ctx.plugins.add(conduit.CONDUIT_PLUGIN)  # no conduit_health handler: Hermes answers "Unknown tool"
    assert conduit.dispatch_conduit({"action": "overview"}, ctx=fake_ctx) == {"ok": False, "error": "missing"}
    explicit = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"})
    assert explicit["status"] == "failed" and conduit._ERRORS["missing"] in explicit["warnings"][-1]
    fake_ctx.call_mcp = lambda *a, **kw: {"data": {"metrics": [], "workouts": []}}
    fake_ctx.config.update(hae_backfill_days=1)
    auto = ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync"})
    assert auto["status"] == "succeeded" and auto["kind"] == "hae_sync"


def test_conduit_not_loaded_is_missing_without_a_dispatch(fake_ctx):
    calls = []
    fake_ctx.tool_handlers["conduit_health"] = lambda args, **kw: calls.append(args)
    with pytest.raises(ToolError, match=re.escape(conduit.MISSING)):
        ops.dispatch(fake_ctx, "caduceus_capture", {"op": "sync", "source": "conduit"})
    assert calls == []


def test_a_secret_never_becomes_the_client_id(fake_ctx, darwin):
    fake_ctx.config.update(oura_client_id_keychain_service="OURA_CLIENT_SECRET")  # both settings name one item
    with pytest.raises(auth.OuraCredentialsError) as caught:
        auth._credentials(fake_ctx, keychain({"OURA_CLIENT_SECRET": "sec-k"}, []))
    assert "sec-k" not in str(caught.value)


def test_client_id_never_reads_the_secret_item(fake_ctx, hermes_secret_scope, monkeypatch, darwin):
    names = {"OURA_CLIENT_SECRET": "sec-hermes"}  # the profile's secret comes from Hermes
    monkeypatch.setattr(hermes_secret_scope, "get_secret", lambda name, default=None: names.get(name, default))
    fake_ctx.config.update(oura_client_id_keychain_service="OURA_CLIENT_SECRET")  # both settings name one item
    calls = []
    with pytest.raises(auth.OuraCredentialsError) as caught:
        auth._credentials(fake_ctx, keychain({"OURA_CLIENT_SECRET": "sec-other-app"}, calls))
    assert str(caught.value) == auth._SAME_ITEM and calls == []


def test_direct_capture_sync_binds_its_own_ctx(fake_ctx):
    fake_ctx.plugins.add(conduit.CONDUIT_PLUGIN)
    seen = []

    def conduit_health(args, **kwargs):
        seen.append(args["action"])
        return json.dumps({"ok": True, "devices": []})

    fake_ctx.tool_handlers["conduit_health"] = conduit_health
    fake_ctx.call_mcp = lambda *a, **kw: {"data": {"metrics": [], "workouts": []}}
    fake_ctx.config.update(hae_backfill_days=1)
    other = type(fake_ctx)()  # an enclosing binding for a different ctx must not be used
    bound = conduit.bind_context(other)
    try:
        result = ops.capture_tool(fake_ctx, {"op": "sync"})
    finally:
        conduit.unbind_context(bound)
    assert seen == ["overview"] and result["kind"] == "hae_sync"
    assert conduit.conduit_available() is False


def test_equal_values_from_different_items_are_refused(fake_ctx, darwin):
    fake_ctx.config.update(oura_client_id_keychain_service="synthetic-id", oura_keychain_service="synthetic-secret")
    with pytest.raises(auth.OuraCredentialsError) as caught:
        auth._credentials(fake_ctx, keychain({"synthetic-id": "same-k", "synthetic-secret": "same-k"}, []))
    assert str(caught.value) == auth._SAME_ITEM
