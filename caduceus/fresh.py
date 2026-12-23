"""Sync when asked: before an answer about recent days, read the live sources whose last good sync is too old.

Off unless ``refresh_after_hours`` is set. It runs the ordinary ``op=sync`` with the caller's session, so a source that
answers only the main conversation still decides for itself, and nothing goes anywhere a sync you ask for wouldn't go.
Each source has its own age and its own job. A question waits at most ``WAIT_S``, and the sync then
finishes in the background. What an answer says about a source comes from the record of its syncs, not from memory.
"""
from __future__ import annotations

import json
import logging
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from typing import NamedTuple

from .core import jobs, paths
from .core.db import open_samples, open_vault, write_txn
from .core.policy import Category, allowed

LOG = logging.getLogger(__name__)
WAIT_S = 10.0
RETRY_S = 900.0         # after a try that failed, was refused or brought nothing for today
_ONE_SYNC = timedelta(minutes=10)  # the phones of one app are read one after another
_LONGEST_S = 1800.0     # how long a job follows a sync that outlives its call
_HAE_LIVE_DAYS = 30     # Health Auto Export can't be asked whether it is still in use
_MORNING = 5            # before this hour nobody expects today's data
_SOURCES = {"oura": ("oura_sync", "Oura"), "conduit": ("conduit_sync", "Conduit"),
            "eva01": ("eva01_sync", "EVA01 Connect"), "hae": ("hae_sync", "Health Auto Export")}
_OURA_OPS = ("scores", "tags", "oura", "sleep_timing", "recovery", "strain", "breathing_review", "checkin")
_OURA_SHARED = ("steps", "active_energy", "sleep_hours")   # the only metrics Oura and the phone sources both answer
_NIGHT_OPS = ("scores", "sleep_timing", "recovery", "breathing_review", "checkin", "check", "brief", "session_plan")
_UNREAD = ("windows_failed", "windows_skipped", "windows_empty", "documents_skipped", "entries_skipped")
_began: dict = {}       # job key -> monotonic time
_no_record: dict = {}   # (data folder, source, "failed" or "nothing_shared", or "refused" and the session) -> when


class Source(NamedTuple):
    good: datetime          # when the last good sync began
    failed: datetime | None  # when a newer sync failed
    unread: bool            # the last sync could not read everything
    newest: str             # the newest day it has sent; for Oura the newest night
    sent: datetime | None   # when the phone last sent anything, as of the last good sync; only EVA01 Connect says so.
                            # Of several phones the one quiet longest: any of them may hold the number asked for
    phones: int             # how many phones that sync read
    before: bool            # synced by a version that did not store the phone's time


def _hours(ctx) -> float:
    from . import ops

    hours = ops._cfg(ctx, "refresh_after_hours")
    return hours if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0 else 0


def _recent(ctx, args) -> bool:
    """Whether the question reaches yesterday or later. A bad date or drug is the tool's own error to report."""
    from . import ops

    limit, op = date.today() - timedelta(days=1), args.get("op")
    if op == "check":
        return True
    try:
        if op == "compare":
            pivot = ops._date(args.get("pivot"), "pivot")
            if pivot is None:
                with ops._Store() as store:
                    pivot, _ = ops._drug_start(store.vault, str(args.get("drug") or "").strip(), ops.policy_for(ctx))
            # Without after_days a compare covers at most 365 days.
            return pivot is not None and pivot + timedelta(days=int(args.get("after_days") or 365) - 1) >= limit
        ends = [ops._date(args.get(key), key) for key in ("end", "to")]
    except (ops.ToolError, ValueError, TypeError, OverflowError):
        return False
    return all(end is None or end >= limit for end in ends)


def sources_for(ctx, tool, args) -> tuple:
    """The live sources that can change this answer; none for DNA, labs, records or a time long past."""
    from .health import oura_metrics, trends

    op, metric = args.get("op"), str(args.get("metric") or "").strip()
    if tool == "caduceus_capture":
        return tuple(_SOURCES) if op in ("brief", "session_plan") else ()
    if tool != "caduceus_trend" or (op == "oura" and not args.get("collection")):
        return ()
    if op in ("check", "recovery"):  # recovery also reads the phone sources' heart readings
        names = tuple(_SOURCES)
    elif op in _OURA_OPS and not (op == "tags" and metric):
        names = ("oura",)
    elif op not in ("series", "compare", "tags"):
        names = ()
    elif metric in oura_metrics.NEW_METRICS or trends.METRICS.get(metric, ("",))[0].startswith("oura:"):
        names = ("oura",)
    elif metric in trends.METRICS:
        names = tuple(name for name in _SOURCES if name != "oura" or metric in _OURA_SHARED)
    else:
        names = ()
    if op == "tags" and "oura" not in names:
        names = ("oura", *names)
    return names if names and _recent(ctx, args) else ()


def _in_use(ctx, name, good) -> bool:
    from .health import conduit, eva01, oura_auth

    if name == "oura":
        return oura_auth.status()["connected"]
    if name == "conduit":
        return conduit.conduit_available(ctx)
    if name == "eva01":
        return eva01.eva01_available(ctx)
    return datetime.now(UTC) - good < timedelta(days=_HAE_LIVE_DAYS)


def _states(home, names) -> dict:
    """What is on record for each source. One that nobody has synced yet stays the user's own step."""
    from .health.trends import type_id

    found = {}
    with jobs.preparing(), closing(open_vault()) as vault, closing(open_samples()) as samples:
        for name in names:
            parser = _SOURCES[name][0]
            good = vault.execute("SELECT max(started_at) FROM import_run WHERE parser=? AND status='succeeded'", (parser,)).fetchone()[0]
            if good is None:
                continue
            good = datetime.fromisoformat(good)
            status, started, finished, counts = vault.execute(
                "SELECT status,started_at,finished_at,counts_json FROM import_run WHERE parser=? AND status<>'running' "
                "ORDER BY id DESC LIMIT 1", (parser,)).fetchone()
            failed = None
            # One of several devices that failed in the same sync has its own note (ops._sync_notes).
            if status != "succeeded" and datetime.fromisoformat(started) - good > timedelta(minutes=1):
                failed = datetime.fromisoformat(finished or started)
            unrecorded = _no_record.get((home, name, "failed"))
            if unrecorded and unrecorded > good:
                failed = max(failed or unrecorded, unrecorded)
            counts = json.loads(counts or "{}")
            today = date.today().isoformat()
            if name == "oura":
                newest = samples.execute(  # only the types that count as sleep: a late nap is not the night
                    "SELECT max(day) FROM oura_document WHERE collection='sleep' AND day<=? "
                    "AND json_extract(record_json,'$.type') IN ('long_sleep','sleep')", (today,))
            else:  # a night belongs to the day it ends, as in trends
                newest = samples.execute(
                    "SELECT max(day) FROM (SELECT CASE type WHEN ? THEN date(end_utc,(tz_offset_min*60+43199)||' seconds') "
                    "ELSE local_day END AS day FROM sample WHERE provider=?) WHERE day<=?", (type_id("sleep_hours"), name, today))
            # The phones of the last good sync; one that has been removed is no longer read and drops out.
            sent = vault.execute("SELECT json_extract(counts_json,'$.phone_last_sent'),json_type(counts_json,'$.phone_last_sent') FROM import_run WHERE id IN (SELECT max(id) "
                                 "FROM import_run WHERE parser=? AND status='succeeded' GROUP BY source_id) AND started_at>=?",
                                 (parser, (good - _ONE_SYNC).isoformat())).fetchall()
            phones, before = len(sent), name == "eva01" and any(row[1] is None for row in sent)
            sent = [datetime.fromisoformat(row[0]) for row in sent if row[0]]
            sent = min((at for at in sent if at <= datetime.now(UTC)), default=None)
            found[name] = Source(good, failed, any(counts.get(key) for key in _UNREAD), newest.fetchone()[0] or "",
                                 sent, phones, before)
    return found


def _overview_error(ctx, name, session_id) -> str | None:
    """Ask first, so a scheduled job, a helper or a phone that shares nothing leaves no failed sync behind."""
    from .health import conduit, eva01

    if name == "eva01":
        reply = eva01.dispatch_eva01({"kind": "overview"}, session_id=session_id, ctx=ctx)
    elif name == "conduit":
        reply = conduit.dispatch_conduit({"action": "overview"}, session_id=session_id, ctx=ctx)
    else:
        return None
    error = reply.get("error") if isinstance(reply, dict) else None
    return "refused" if error in ("subagent", "unauthorized") else error if error == "nothing_shared" else None


def _key(home, name) -> str:
    return f"refresh:{home}:{name}"


def _sync(ctx, home, name, session_id) -> None:
    from . import ops

    # Health syncs take turns anyway. In this order, so a slow phone can't keep Oura's quick answer waiting.
    turn = time.monotonic() + WAIT_S
    for earlier in list(_SOURCES)[:list(_SOURCES).index(name)]:
        jobs.join(_key(home, earlier), max(0.0, turn - time.monotonic()))
    parser, status = _SOURCES[name][0], "failed"
    with closing(open_vault()) as vault:
        last = vault.execute("SELECT coalesce(max(id),0) FROM import_run").fetchone()[0]
    try:
        if error := _overview_error(ctx, name, session_id):
            _no_record[(home, name, error) + ((session_id,) if error == "refused" else ())] = datetime.now(UTC)
            return
        status = ops._bound_sync(ctx, {"op": "sync", "source": name}, session_id).get("status")
        deadline = time.monotonic() + _LONGEST_S
        while status in ("running", "busy") and _active(parser) and time.monotonic() < deadline:
            time.sleep(0.2)
    except Exception as exc:  # the answer from stored data matters more
        LOG.info("sync before an answer failed for %s (%s)", name, type(exc).__name__)
    with closing(open_vault()) as vault, write_txn(vault):
        # Nobody may have seen these runs fail, so the next op=sync still says so.
        failed = vault.execute("UPDATE import_run SET progress_json=json_remove(coalesce(progress_json,'{}'),'$.reported') "
                               "WHERE parser=? AND id>? AND status IN ('failed','interrupted')", (parser, last)).rowcount
    if status == "failed" and not failed:
        _no_record[home, name, "failed"] = datetime.now(UTC)


def _active(parser) -> bool:
    """Whether a sync of this kind runs in this process, for example one the user asked for."""
    with jobs._LOCK:
        return any(key.startswith(parser.replace("_", "-")) and job.is_alive() for key, job in jobs._ACTIVE.items())


def _waiting_for_today(source) -> bool:
    return datetime.now().hour >= _MORNING and source.newest < date.today().isoformat()


def _quiet(source, hours) -> bool:
    """The phone itself has sent nothing for longer than the setting, however fresh the sync is."""
    return source.sent is not None and datetime.now(UTC) - source.sent >= timedelta(hours=hours)


def _just(when) -> bool:
    return when is not None and datetime.now(UTC) - when < timedelta(seconds=RETRY_S)


def _unanswered(home, name, session_id, source) -> str | None:
    """Why the source gave nothing at a recent try that left no record. A refusal counts for that conversation only."""
    for kind, key in (("subagent", (home, name, "refused", session_id)), ("nothing_shared", (home, name, "nothing_shared"))):
        when = _no_record.get(key)
        if _just(when) and when > source.good:
            return kind
    return None


def refresh(ctx, tool, args, session_id=None) -> list[str]:
    """Sync what is due, then say per source what the answer could not include."""
    from . import ops
    from .health import oura_auth, oura_metrics

    hours, until = _hours(ctx), time.monotonic() + WAIT_S
    if not hours or not allowed(ops.policy_for(ctx), Category.WELLNESS):
        return []
    chosen, metric = ops._sync_sources(ctx), str(args.get("metric") or "")
    names = sources_for(ctx, tool, args)
    if not names:
        return []
    home, nights = str(paths.data_dir()), args.get("op") in _NIGHT_OPS or "sleep" in metric or metric.startswith("night_")
    extension = args.get("op") in _OURA_OPS or metric in oura_metrics.NEW_METRICS  # stored by a second Oura pass
    reconnect = "oura" in names and oura_auth.status()["needs_reconnect"]
    keys = {name: _key(home, name) for name in names}

    def look():
        return {name: source for name, source in _states(home, names).items() if _in_use(ctx, name, source.good)}

    def due(name, source):
        if "auto" not in chosen and name not in chosen:  # not synced, but its stored data still answers
            return False
        age = datetime.now(UTC) - source.good
        if (name == "oura" and reconnect) or _just(source.failed) or _unanswered(home, name, session_id, source):
            return False
        return age >= timedelta(hours=hours) or (
            not _just(source.good) and (_quiet(source, hours) or source.before
                                        or (nights or name != "oura") and _waiting_for_today(source)))

    def pending(name):
        return jobs.is_active(keys[name]) or (name == "oura" and extension and jobs.is_active("oura-ext"))

    states, running, tried = look(), set(), set()
    for _ in range(2):  # a second time for a source that another conversation's job could not read
        started = set()  # such a job may be over before the next line runs
        for name, source in states.items():
            if name not in tried and due(name, source) and not jobs.is_active(keys[name]):
                started.add(name)
                _began[keys[name]] = time.monotonic()
                jobs.submit(keys[name], lambda name=name: _sync(ctx, home, name, session_id), wait_s=0)
        tried |= started
        waited = [name for name in states if name in started or pending(name)]
        for name in waited:
            end = min(until, _began.get(keys[name], time.monotonic()) + WAIT_S)
            jobs.join(keys[name], max(0.0, end - time.monotonic()))
            if name == "oura" and extension:
                jobs.join("oura-ext", max(0.0, end - time.monotonic()))
        if not waited:
            if running:  # they ended while the states were read
                running, states = set(), look()
            break
        running = {name for name in waited if pending(name)}  # before the states: they must not be older
        states = look()
    return [note for name, source in states.items()
            if (note := _note(home, name, source, hours, session_id, name in running, name == "oura" and reconnect, nights,
                                          "auto" in chosen or name in chosen))]


def _note(home, name, source, hours, session_id, running, reconnect, nights, synced) -> str | None:
    from .health import conduit, eva01, oura_auth

    label, at = _SOURCES[name][1], source.good.astimezone()
    sent = f"{source.sent.astimezone():%Y-%m-%d %H:%M}" if _quiet(source, hours) else ""
    phone = "one of the phones" if source.phones > 1 else "the phone"
    stored = f"{label}: the data here is from the sync of {at:%Y-%m-%d %H:%M}{sent and f', and {phone} had last sent health data at {sent}'}."
    if running:
        return f"{stored} A new sync is still running; ask again in a minute."
    if reconnect:
        return f"{stored} {oura_auth.RECONNECT}"
    if reason := _unanswered(home, name, session_id, source):
        return f"{stored} {(conduit if name == 'conduit' else eva01)._ERRORS[reason]}"
    if source.failed:
        again = f" Caduceus tries again at a question about {RETRY_S / 60:.0f} minutes later." if synced else ""
        return f"{stored} A newer sync failed.{again}"
    if datetime.now(UTC) - source.good >= timedelta(hours=hours):
        return stored
    if not _waiting_for_today(source) or (name == "oura" and not nights):
        return f"{label}: read at {at:%H:%M}, but {phone} had last sent health data at {sent}." if sent else None
    sent = f" The last health data from {phone} came at {sent}." if sent else ""
    after = f"after {source.newest} yet" if source.newest else "yet"
    if source.unread:
        return f"{label}: read at {at:%H:%M}, but Caduceus could not read everything it sent and has no readings {after}.{sent}"
    read = f"{label}: read at {at:%H:%M} without a problem, but"
    if name == "oura":
        return f"{read} it has no night {after}. The ring may not have passed it on to the Oura app."
    if name == "hae":
        return f"{read} it had no readings {after}."
    return f"{read} the phone hasn't sent any readings {after}.{sent}"
