"""Shared fixtures. FakeCtx follows heartbeat2's Hermes-loader package pattern; the network is
blocked for every test; each test gets its own data directory; real-file checks are opt-in."""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_SOCKET_CONNECT = socket.socket.connect
_SOCKET_BIND = socket.socket.bind
sys.path.insert(0, str(PLUGIN_ROOT))
# The repo root has its own __init__.py (the Hermes loader entry). Import the inner package now, so pytest never
# imports the root under the name "caduceus" when a single test file runs.
import caduceus  # noqa: E402,F401


class FakeCtx:
    def __init__(self, config=None):
        self.config = dict(config or {})
        self.tools, self.commands, self.cli_commands = {}, {}, {}
        self.skills, self.blueprints, self.hooks = {}, {}, {}
        self.plugins, self.tool_handlers = set(), {}

    def has_plugin(self, plugin_id):
        return plugin_id in self.plugins

    def dispatch_tool(self, tool_name, args, **kwargs):
        handler = self.tool_handlers.get(tool_name)
        if handler is None:
            return json.dumps({"error": f"Unknown tool: {tool_name}"})
        return handler(args, **kwargs)

    def register_tool(self, name, **kwargs):
        self.tools[name] = kwargs

    def register_command(self, name, **kwargs):
        self.commands[name] = kwargs

    def register_cli_command(self, name, **kwargs):
        self.cli_commands[name] = kwargs

    def register_skill(self, name, path, description="", frontmatter=None):
        self.skills[name] = {"path": Path(path), "description": description}

    def register_automation_blueprint(self, key, **kwargs):
        self.blueprints[key] = kwargs

    def register_hook(self, hook_name, callback, **kwargs):
        self.hooks.setdefault(hook_name, []).append(callback)

    def get_config(self, key, default=None):
        return self.config.get(key, default)

    def set_config(self, key, value):
        self.config[key] = value


def load_plugin_package():
    name = "hermes_plugins_test.caduceus"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, PLUGIN_ROOT / "__init__.py", submodule_search_locations=[str(PLUGIN_ROOT)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("hermes_plugins_test", type(sys)("hermes_plugins_test"))
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def pytest_configure(config):
    config.addinivalue_line("markers", "private: reads real files from CADUCEUS_PRIVATE_DIR; local only, never CI")
    config.addinivalue_line("markers", "network: may use the network; opt-in with CADUCEUS_NETWORK_TESTS=1")
    # The data_dir fixture seals each test. This is for what runs outside it, for example after monkeypatch.undo():
    # without it, the code would open the vault in the developer's real Hermes home.
    sealed = tempfile.mkdtemp(prefix="caduceus-tests-")
    config.add_cleanup(lambda: shutil.rmtree(sealed, ignore_errors=True))
    os.environ["HERMES_HOME"] = os.path.join(sealed, "hermes-home")
    os.environ["CADUCEUS_DATA_DIR"] = os.path.join(sealed, "plugin-data")


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.get_closest_marker("private") and not os.environ.get("CADUCEUS_PRIVATE_DIR"):
            item.add_marker(pytest.mark.skip(reason="set CADUCEUS_PRIVATE_DIR to run real-file checks locally"))
        if item.get_closest_marker("network") and os.environ.get("CADUCEUS_NETWORK_TESTS") != "1":
            item.add_marker(pytest.mark.skip(reason="network tests are opt-in"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch, request):
    if request.node.get_closest_marker("network"):
        return

    def refused(*args, **kwargs):
        raise AssertionError("unit tests must not use the network")

    for attr in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, attr, refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)


@pytest.fixture
def allow_loopback(monkeypatch, no_network):
    def loopback_only(operation):
        def invoke(sock, address):
            permitted = {socket.AF_INET: "127.0.0.1", socket.AF_INET6: "::1"}
            if not isinstance(address, tuple) or not address or address[0] != permitted.get(sock.family):
                raise AssertionError("listener tests may use only loopback sockets")
            return operation(sock, address)

        return invoke

    monkeypatch.setattr(socket.socket, "connect", loopback_only(_SOCKET_CONNECT))
    monkeypatch.setattr(socket.socket, "bind", loopback_only(_SOCKET_BIND))


@pytest.fixture(autouse=True)
def no_keychain(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith("OURA_"):
            monkeypatch.delenv(key)

    def check(argv):
        command = argv[0] if isinstance(argv, (list, tuple)) and argv else argv
        if isinstance(command, (str, bytes, os.PathLike)) and os.fsdecode(command).endswith("security"):
            raise AssertionError("tests must never read the Keychain")

    def guarded(call):
        def invoke(*args, **kwargs):
            check(args[0] if args else kwargs.get("args"))
            return call(*args, **kwargs)

        return invoke

    class GuardedPopen(subprocess.Popen):
        def __init__(self, args, *other, **kwargs):
            check(args)
            super().__init__(args, *other, **kwargs)

    monkeypatch.setattr(subprocess, "run", guarded(subprocess.run))
    monkeypatch.setattr(subprocess, "check_output", guarded(subprocess.check_output))
    monkeypatch.setattr(subprocess, "Popen", GuardedPopen)


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    root = tmp_path / "plugin-data"
    root.mkdir()
    monkeypatch.setenv("CADUCEUS_DATA_DIR", str(root))
    # Seal every test off from a real Hermes home on the developer's machine.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    return root


@pytest.fixture
def vault(data_dir):
    from caduceus.core.db import open_vault

    conn = open_vault(data_dir / "vault.db")
    yield conn
    conn.close()


@pytest.fixture
def samples(data_dir):
    from caduceus.core.db import open_samples

    conn = open_samples(data_dir / "samples.db")
    yield conn
    conn.close()


@pytest.fixture
def fake_ctx():
    return FakeCtx()


@pytest.fixture(autouse=True)
def hermes_secret_scope(monkeypatch):
    """Hermes's agent.secret_scope: the real one when Hermes is importable (the real-loader job), otherwise a
    stand-in that behaves like it with no profile scope and no multiplexing (get_secret reads the process env).
    Tests that need another answer replace get_secret."""
    from types import ModuleType

    try:
        real = importlib.util.find_spec("agent.secret_scope") is not None
    except (ImportError, ValueError):
        real = False
    if real:  # never shadow a real Hermes "agent" package
        return importlib.import_module("agent.secret_scope")
    package, module = ModuleType("agent"), ModuleType("agent.secret_scope")
    module.reads = []

    def get_secret(name, default=None):
        module.reads.append(name)
        return os.environ.get(name, default)

    module.get_secret, package.secret_scope = get_secret, module
    monkeypatch.setitem(sys.modules, "agent", package)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", module)
    return module


@pytest.fixture(autouse=True)
def join_oura_extension(data_dir, no_network, no_keychain):
    yield
    from caduceus.core.jobs import join

    assert join("oura-ext", timeout=190)


@pytest.fixture
def private_dir():
    """Directory with the maintainer's real files, for local-only checks. Never set in CI."""
    return Path(os.environ["CADUCEUS_PRIVATE_DIR"])
