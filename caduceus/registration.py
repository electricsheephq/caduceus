"""Registration: four tools, ``/caduceus``, five skills, the vault-hint hook and two automation blueprints.

Registration reads the phone app list through Hermes. Databases open when tools or commands run.
"""
from __future__ import annotations

from pathlib import Path
from queue import Empty, SimpleQueue
from secrets import token_hex
from threading import Lock, current_thread
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
SKILLS = (
    ("caduceus-setup", "Set up Caduceus: import DNA, health and records files, then choose privacy and research watches."),
    ("caduceus-guide", "Answer health and DNA questions from the local Caduceus vault, with sources and honest limits."),
    ("caduceus-research", "Run a Caduceus research watch and write its digest."),
    ("caduceus-session", "Walk someone through their DNA and health data for the first time, with consent before sensitive results."),
    ("caduceus-report-problem", "Caduceus: report a bug or problem"),
)

_DECLARATION_WAIT_S = 3.0
_CONTEXT_LOCK = Lock()


def phone_plugin_loaded(ctx, plugin):
    try:
        return ctx.has_plugin(plugin) is True
    except Exception:
        return False


def parse_phone_apps(configured):
    from .tools import ToolError

    if not isinstance(configured, list):
        raise ToolError("Set phone_apps in config.yaml as a list of plugin:tool:Label entries.")
    apps, labels, pairs = [], set(), set()
    for entry in configured:
        parts = entry.split(":", 2) if isinstance(entry, str) else []
        if len(parts) != 3 or not all(part.strip() for part in parts):
            raise ToolError("Each phone_apps entry must be plugin:tool:Label with all three parts.")
        plugin, tool, label = (part.strip() for part in parts)
        pair = (plugin, tool)
        if pair == ("eva-pocket", "eva01_health"):
            raise ToolError("eva-pocket:eva01_health is reserved. Use source=eva01 to sync it.")
        if label in labels or pair in pairs:
            raise ToolError("phone_apps requires unique labels and unique plugin/tool pairs.")
        apps.append((plugin, tool, label))
        labels.add(label)
        pairs.add(pair)
    return apps


class _PhoneDeclarations:
    """Keep subscriptions and in-flight queries on one Caduceus plugin context."""

    def __init__(self):
        self.active = True
        self.subscribed = set()
        self.subscribe_lock = Lock()
        self.pending = {}
        self.last_observed = frozenset()  # settings display only

    def close(self):
        self.active = False
        self.pending.clear()
        self.last_observed = frozenset()

    def subscribe(self, ctx, apps):
        from .health.phoneapp import CONTRACT

        def receive_for(plugin):
            def receive(query_id=None, contract=None, tool=None, **_payload):
                if contract != CONTRACT or not isinstance(query_id, str) or not isinstance(tool, str):
                    return
                answers = self.pending.get(query_id)
                if answers is not None:
                    answers.put((plugin, tool))
            return receive

        subscribe = getattr(ctx, "subscribe", None)
        if not callable(subscribe):
            return
        with self.subscribe_lock:
            for plugin, _, _ in apps:
                if not self.active or plugin in self.subscribed:
                    continue
                try:
                    subscribe(f"{plugin}:phone_app", receive_for(plugin))
                except Exception:
                    continue
                self.subscribed.add(plugin)

    def ask(self, ctx, apps):
        self.subscribe(ctx, apps)
        expected = {(plugin, tool) for plugin, tool, _ in apps
                    if tool.endswith("_health") and phone_plugin_loaded(ctx, plugin)}
        found = set()
        # A sync delivered inside a Hermes event callback cannot wait for that same worker to answer.
        if not self.active or current_thread().name == "hermes-plugin-events":
            return found
        query_id = token_hex(8)
        answers = SimpleQueue()
        self.pending[query_id] = answers
        deadline = monotonic() + _DECLARATION_WAIT_S
        try:
            try:
                emitted = ctx.emit("phone_app_query", {"query_id": query_id})
            except Exception:
                return found
            if emitted == 0:
                return found
            while expected - found and self.active:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                pair = answers.get(timeout=remaining)
                if pair in expected and monotonic() <= deadline:
                    found.add(pair)
        except Empty:
            pass
        finally:
            self.pending.pop(query_id, None)
            self.last_observed = frozenset(found) if self.active else frozenset()
        return found if self.active else set()


def phone_declarations(ctx):
    with _CONTEXT_LOCK:
        state = getattr(ctx, "_caduceus_phone_declarations", None)
        if state is None:
            state = _PhoneDeclarations()
            ctx._caduceus_phone_declarations = state
            on_unload = getattr(ctx, "on_unload", None)
            if callable(on_unload):
                on_unload(state.close)
    return state


def register(ctx):
    if not callable(getattr(ctx, "register_tool", None)):
        return None
    from . import tools

    for spec in tools.TOOLS:
        ctx.register_tool(
            name=spec["name"], toolset="caduceus", schema=spec, handler=tools.make_handler(spec["name"], ctx),
            description=spec["description"], emoji="⚕️",
        )
    ctx.register_command(
        name="caduceus", handler=lambda raw: tools.command(ctx, raw),
        description="Caduceus health and DNA vault: status, privacy settings, imports, erase",
        args_hint=("[status|privacy [open|standard]|hide|show|unlock|lock <category>|imports|demo|erase [confirm]|"
                   "oura connect|finish <url>|status|disconnect|help]"),
    )
    skill = getattr(ctx, "register_skill", None)
    if callable(skill):
        for name, description in SKILLS:
            skill(name, ROOT / "skills" / name / "SKILL.md", description)
    hook = getattr(ctx, "register_hook", None)
    if callable(hook):
        from . import hint

        try:
            hook("pre_llm_call", lambda **kwargs: hint.pre_llm_call(ctx, **kwargs))
        except Exception:  # a Hermes without this hook still gets the tools
            pass
    blueprint = getattr(ctx, "register_automation_blueprint", None)
    if callable(blueprint):
        from .blueprints import BLUEPRINTS

        for key, fields in BLUEPRINTS:
            blueprint(key, **fields)
    if callable(getattr(ctx, "subscribe", None)):
        try:
            apps = parse_phone_apps(ctx.get_config("phone_apps", []))
        except Exception:
            apps = []  # invalid config is reported by the settings and sync tools
        if apps:
            phone_declarations(ctx).subscribe(ctx, apps)
    return True
