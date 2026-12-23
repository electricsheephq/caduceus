"""Sync when asked: before an answer about recent days, read the live sources whose last good sync is too old.

Off unless ``refresh_after_hours`` is set. It runs the ordinary ``op=sync`` with the caller's session, so a source that
answers only the main conversation still decides for itself, and nothing goes anywhere a sync you ask for wouldn't go.
Each source has its own age. One sync serves every question asked meanwhile, and no question waits longer than
``WAIT_S`` after it began; the sync then finishes in the background.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta

from .core import jobs, paths
from .core.db import open_samples, open_vault
from .core.policy import Category, allowed

LOG = logging.getLogger(__name__)
WAIT_S = 10.0
RETRY_S = 900.0         # after a try that failed, was refused or brought nothing for today
_HAE_LIVE_DAYS = 30     # Health Auto Export can't be asked whether it is still in use
_MORNING = 5            # before this hour nobody expects today's data
_SOURCES = {"oura": ("oura_sync", "Oura"), "conduit": ("conduit_sync", "Conduit"),
            "eva01": ("eva01_sync", "EVA01 Connect"), "hae": ("hae_sync", "Health Auto Export")}
_OURA_OPS = ("scores", "tags", "oura", "sleep_timing", "recovery", "strain", "breathing_review", "checkin")
_REFUSED = ("subagent", "unauthorized")
_LOCK = threading.Lock()
_tried: dict = {}       # (data folder, source) -> (monotonic time, outcome, session)
_began: dict = {}       # data folder -> monotonic time


def _hours(ctx) -> float:
    from . import ops

    hours = ops._cfg(ctx, "refresh_after_hours")
    return hours if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0 else 0


def _recent(args) -> bool:
    """Whether the question reaches yesterday or later. A malformed date is the tool's own error to report."""
    limit = date.today() - timedelta(days=1)
    try:
        for key in ("end", "to"):
            if args.get(key) and date.fromisoformat(str(args[key])[:10]) < limit:
                return False
        if args.get("op") == "compare" and args.get("pivot"):
            after = args.get("after_days") or 365  # a compare without after_days covers at most 365 days
            return date.fromisoformat(str(args["pivot"])[:10]) + timedelta(days=int(after) - 1) >= limit
    except (ValueError, TypeError, OverflowError):
        return False
    return True


def sources_for(tool, args) -> tuple:
    """The live sources that can change this answer; none for DNA, labs, records or a time long past."""
    op = args.get("op")
    if tool == "caduceus_capture":
        return tuple(_SOURCES) if op == "brief" else ()
    if tool != "caduceus_trend" or not _recent(args):
        return ()
    if op in _OURA_OPS:
        return ("oura",)
    if op == "check":
        return tuple(_SOURCES)
    if op in ("series", "compare"):
        from .health import oura_metrics, trends

        metric = str(args.get("metric") or "").strip()
        if metric in oura_metrics.NEW_METRICS or (metric in trends.METRICS and trends.METRICS[metric][0].startswith("oura:")):
            return ("oura",)
        return tuple(_SOURCES) if metric in trends.METRICS else ()
    return ()


def _in_use(ctx, name, good) -> bool:
    from .health import conduit, eva01, oura_auth

    if name == "oura":
        return oura_auth.status()["connected"]
    if name == "conduit":
        return conduit.conduit_available(ctx)
    if name == "eva01":
        return eva01.eva01_available(ctx)
    return datetime.now(UTC) - good < timedelta(days=_HAE_LIVE_DAYS)


def _good(names) -> dict:
    """When each source's last good sync began. A source nobody has synced yet stays the user's own step."""
    with closing(open_vault()) as vault:
        rows = dict(vault.execute("SELECT parser,max(started_at) FROM import_run WHERE status='succeeded' GROUP BY parser"))
    return {name: datetime.fromisoformat(rows[_SOURCES[name][0]]) for name in names if rows.get(_SOURCES[name][0])}


def _newest(names) -> dict:
    """The newest day each source has sent: for Oura the newest night, else the newest day with any reading."""
    with closing(open_samples()) as samples:
        found = {name: samples.execute("SELECT max(day) FROM oura_document WHERE collection='sleep'").fetchone()[0]
                 if name == "oura" else
                 samples.execute("SELECT max(date(start_utc, tz_offset_min || ' minutes')) FROM sample WHERE provider=?",
                                 (name,)).fetchone()[0] for name in names}
    return {name: day for name, day in found.items() if day}


def _refused(ctx, name, session_id) -> bool:
    """Ask first, so a scheduled job or a helper leaves no failed sync behind."""
    from .health import conduit, eva01

    if name == "eva01":
        reply = eva01.dispatch_eva01({"kind": "overview"}, session_id=session_id, ctx=ctx)
    elif name == "conduit":
        reply = conduit.dispatch_conduit({"action": "overview"}, session_id=session_id, ctx=ctx)
    else:
        return False
    return isinstance(reply, dict) and reply.get("error") in _REFUSED


def _sync_one(ctx, name, session_id) -> str:
    from . import ops

    try:
        if _refused(ctx, name, session_id):
            return "refused"
        status = ops._bound_sync(ctx, {"op": "sync", "source": name}, session_id).get("status")
    except Exception as exc:  # the answer from stored data matters more
        LOG.info("sync before an answer failed for %s (%s)", name, type(exc).__name__)
        return "failed"
    return status if status in ("succeeded", "running", "busy") else "failed"


def _outcome(home, name, session_id) -> str | None:
    """What the last try brought, while it still counts. A refusal counts only for the conversation that got it."""
    at, outcome, session = _tried.get((home, name), (None, None, None))
    if at is None or time.monotonic() - at >= RETRY_S or (outcome == "refused" and session != session_id):
        return None
    return outcome


def _due(home, name, good, newest, hours, session_id) -> bool:
    if _outcome(home, name, session_id):
        return False
    age = datetime.now(UTC) - good[name]
    return age >= timedelta(hours=hours) or (age >= timedelta(seconds=RETRY_S) and _waiting_for_today(name, newest))


def _waiting_for_today(name, newest) -> bool:
    return name != "hae" and datetime.now().hour >= _MORNING and newest.get(name, "") < date.today().isoformat()


def refresh(ctx, tool, args, session_id=None) -> list[str]:
    """Sync what is due, then say per source what the answer could not include."""
    from . import ops

    hours = _hours(ctx)
    names = sources_for(tool, args) if hours else ()
    if not names or not allowed(ops.policy_for(ctx), Category.WELLNESS):
        return []
    chosen = ops._sync_sources(ctx)
    good = {name: at for name, at in _good([n for n in names if "auto" in chosen or n in chosen]).items()
            if _in_use(ctx, name, at)}
    home, key = str(paths.data_dir()), "refresh"
    newest = _newest(good)
    with _LOCK:
        due = [name for name in good if _due(home, name, good, newest, hours, session_id)]
        if due and not jobs.is_active(key):
            def run():
                for name in due:
                    outcome = _sync_one(ctx, name, session_id)
                    _tried[home, name] = time.monotonic(), outcome, session_id

            _began[home] = time.monotonic()
            jobs.submit(key, run, wait_s=0)
    if home in _began:
        jobs.join(key, max(0.0, _began[home] + WAIT_S - time.monotonic()))
    about_nights = names == ("oura",) or "sleep" in str(args.get("metric"))
    return _notes(home, good, hours, session_id, jobs.is_active(key), about_nights)


def _notes(home, before, hours, session_id, running, about_nights) -> list[str]:
    good, newest, notes = _good(before), _newest(before), []
    for name, at in good.items():
        label = _SOURCES[name][1]
        old = datetime.now(UTC) - at >= timedelta(hours=hours)
        stored = f"{label}: the data here is from the sync of {at.astimezone():%Y-%m-%d %H:%M}."
        outcome = _outcome(home, name, session_id)
        if old and (running or outcome in ("running", "busy")):
            notes.append(f"{stored} A new sync is still running; ask again in a minute.")
        elif outcome == "failed":
            notes.append(f"{stored} A newer sync failed. Caduceus tries again at a question in about {RETRY_S / 60:.0f} minutes.")
        elif outcome == "refused":
            notes.append(f"{stored} {label} can be read only from the main conversation.")
        elif not old and _waiting_for_today(name, newest) and name in newest and (name != "oura" or about_nights):
            notes.append(
                f"Oura: read at {at.astimezone():%H:%M} without a problem, but it has no night after {newest[name]} yet. "
                "The ring may not have passed it on to the Oura app." if name == "oura" else
                f"{label}: read at {at.astimezone():%H:%M} without a problem, but the phone hasn't sent anything after "
                f"{newest[name]} yet.")
    return notes
