"""Axis 5 bounds when readiness and sleep have different acceptance rules."""
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from caduceus.core.db import open_samples, open_vault
from caduceus.health import oura
from test_v062_oura_recovery import wire_sync
from test_v061_oura_sequences import document_rows, run_step, sequence_reads, shared_bounds_sequence


@pytest.mark.parametrize("inclusive", [False, True])
@pytest.mark.parametrize("revise_readiness", [False, True])
def test_returned_readiness_uses_observed_sleep_offset(samples, vault, inclusive, revise_readiness):
    initial, partial, final = sequence_reads(shared_bounds_sequence(revise_readiness))

    def sync(step):
        run_step(samples, vault, step, established=False, inclusive=inclusive, legacy_scopes_only=True)

    def readiness():
        return tuple(samples.execute(
            "SELECT value,start_utc,end_utc,tz_offset_min,source_id FROM sample WHERE type='oura:readiness_score'"
        ).fetchone())

    def sleep_projection():
        metrics = (*oura._DAY_FIELDS["sleep"], *(metric for metric, *_ in oura.DAY_METRICS["sleep"]),
                   "sleep_hours", "hrv_rmssd")
        kind_placeholders = ",".join("?" for _ in metrics)
        stored = [tuple(row)[1:] for row in samples.execute(
            f"SELECT * FROM sample WHERE type IN ({kind_placeholders}) ORDER BY dedupe_key",
            tuple(oura.type_id(metric) for metric in metrics))]
        rollups = [tuple(row) for row in samples.execute(
            f"SELECT * FROM daily_rollup WHERE metric IN ({kind_placeholders}) ORDER BY metric,day", metrics)]
        return stored, rollups

    sync(initial)
    source_id = readiness()[-1]
    assert readiness() == (62, "2024-03-08T22:00:00Z", "2024-03-09T22:00:00Z", 120, source_id)
    raw_sleep = document_rows(samples, "sleep")
    projection = sleep_projection()

    sync(partial)
    assert document_rows(samples, "sleep") == raw_sleep
    assert sleep_projection() == projection
    expected = (75 if revise_readiness else 62, "2024-03-09T05:00:00Z", "2024-03-10T05:00:00Z", -300, source_id)
    assert readiness() == expected

    sync(final)
    assert document_rows(samples, "sleep") != raw_sleep
    assert readiness() == expected


def test_dateonly_bounds_follow_returned_records_and_keep_omitted_winners():
    day, next_day = "2024-03-09", "2024-03-10"
    winner = {"id": "a-winner", "day": day, "spo2_percentage": {"average": 97}}
    survivor = {"id": "z-survivor", "day": day, "spo2_percentage": {"average": 96}}
    schedules = ((0, 120), (120, 120), (-300, -300), (540, 540), (120, -300, 540), (120, 60))

    def sleep(ident, when, offset):
        zone = timezone(timedelta(minutes=offset))
        stamp = datetime.fromisoformat(when + "T03:00:00").replace(tzinfo=zone).isoformat()
        return {"id": ident, "day": when, "type": "long_sleep", "total_sleep_duration": 3600, "bedtime_start": stamp}

    def expected(when, offset, value, source_id):
        start = datetime.fromisoformat(when).replace(tzinfo=timezone(timedelta(minutes=offset)))
        first, end = [t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                      for t in (start, start + timedelta(days=1))]
        return when, value, offset, first, end, source_id

    for schedule in schedules:
        for case in ("new", "returned", "moved", "omitted"):
            with closing(open_samples(":memory:")) as s, closing(open_vault(":memory:")) as v:
                initial = [] if case == "new" else [survivor, winner] if case == "moved" else [winner]
                result = wire_sync(s, v, {"daily_spo2": initial, "sleep": [sleep("initial", day, schedule[0])]},
                                   scopes=["spo2", "daily"])
                assert result.status == "succeeded"
                for offset in schedule[1:]:
                    doc = {**winner, "day": next_day} if case == "moved" else winner
                    reply = [] if case == "omitted" else [doc]
                    result = wire_sync(s, v, {"daily_spo2": reply, "sleep": [sleep("next", next_day, offset)]},
                                       scopes=["spo2", "daily"])
                    assert result.status == "succeeded"
                    rows = [tuple(row) for row in s.execute(
                        "SELECT local_day,value,tz_offset_min,start_utc,end_utc,source_id FROM sample "
                        "WHERE type='oura:spo2_sleep' ORDER BY local_day")]
                    if case == "moved":
                        assert rows == [expected(day, schedule[0], 96, result.source_id),
                                        expected(next_day, offset, 97, result.source_id)]
                    else:
                        minutes = schedule[0] if case == "omitted" else offset
                        assert rows == [expected(day, minutes, 97, result.source_id)]
