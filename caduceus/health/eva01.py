"""EVA01 Connect's legacy phone-app spec and local Hermes tool adapter."""
from __future__ import annotations

import json
from contextvars import ContextVar

from ..core.contracts import ImportResult
from . import phoneapp

PARSER = "eva01_sync"
PARSER_VERSION = "1"
MISSING = "EVA01 Connect (eva-pocket) is not installed in this Hermes profile."
EVA01_PLUGIN = "eva-pocket"
_UNKNOWN_TOOL = "Unknown tool: eva01_health"
_CTX = ContextVar("caduceus_eva01_ctx", default=None)
_ERRORS = {
    "missing": "EVA01 Connect is loaded, but its health tool is not available in this Hermes profile.",
    "subagent": "EVA01 Connect shares health data only with the main conversation. Run the sync there.",
    "nothing_shared": "EVA01 Connect has no health data synced yet. Open EVA01 Connect on your iPhone to sync.",
}
_REPLY_KEYS = {"daily": "days", "sleep": "nights", "workouts": "workouts"}
_KINDS = {"daily": "metrics", "sleep": "sleep", "workouts": "workouts"}
# Rows the bridge returns at most per request (pocket/device_store.py); a reply at the cap may be cut short.
_CAPS = {"daily": 400, "sleep": 400, "workouts": 500}
# EVA01 Connect uploads at most its last 60 days at once (HealthCollector: min(days, 60)), so anything that reaches the
# bridge after a successful sync is dated at most 60 days before that sync's last day. Later syncs therefore read again
# from this many days before it (one day of slack each way for time zones), or eva01_backfill_days if that is shorter;
# upserts make the re-read idempotent. If the app ever uploads more than 60 days at once (the bridge accepts 90),
# raise this to match.
_REREAD_DAYS = 62
# Daily totals; every other metric is a daily summary (average).
_CUMULATIVE = frozenset({"steps", "distance_walking_running", "distance_cycling", "active_energy", "exercise_time",
                         "stand_time", "flights_climbed"})
_LIMIT = 1e9  # no real daily value comes near this; larger finite values would overflow rollup sums


def bind_context(ctx):
    return _CTX.set(ctx)


def unbind_context(bound) -> None:
    _CTX.reset(bound)


def eva01_available(ctx=None) -> bool:
    """Whether the eva-pocket plugin providing eva01_health is loaded in this profile."""
    ctx = _CTX.get() if ctx is None else ctx
    try:
        return ctx is not None and ctx.has_plugin(EVA01_PLUGIN) is True
    except Exception:
        return False


def dispatch_eva01(args: dict, *, session_id=None, ctx=None) -> dict | None:
    """Call eva01_health through Hermes's public plugin API, preserving session_id for main-chat gating."""
    ctx = _CTX.get() if ctx is None else ctx
    if ctx is None:
        return None
    try:
        reply = ctx.dispatch_tool("eva01_health", args, session_id=session_id)
        if isinstance(reply, str):
            reply = json.loads(reply)
    except Exception:
        return None
    if not isinstance(reply, dict):
        return None
    if set(reply) == {"error"} and reply["error"] == _UNKNOWN_TOOL:
        return {"ok": False, "error": "missing"}
    return reply


def _spec() -> phoneapp.PhoneAppSpec:
    # Read the adapter's settings at call time so module overrides still apply.
    return phoneapp.PhoneAppSpec(
        parser=PARSER,
        parser_version=PARSER_VERSION,
        provider="eva01",
        label="EVA01",
        name="EVA01 Connect",
        errors=_ERRORS,
        reply_keys=_REPLY_KEYS,
        kinds=_KINDS,
        caps=_CAPS,
        reread_days=_REREAD_DAYS,
        cumulative=_CUMULATIVE,
        limit=_LIMIT,
    )


def devices_for(overview):
    return phoneapp.devices_for(_spec(), overview)


def source_for(vault, device_id, label):
    return phoneapp.source_for(_spec(), vault, device_id, label)


def sync_eva01(call, samples, vault, *, backfill_days, today, preference=None, cancel=None,
               device_id=None) -> ImportResult:
    return phoneapp.sync(_spec(), call, samples, vault, backfill_days=backfill_days, today=today,
                         preference=preference, cancel=cancel, device_id=device_id)
