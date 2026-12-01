"""Synthetic regressions for reply-scoped Oura sleep and event projections."""
from test_v050_oura_sync import DAY, doc, sync, values
from test_v060_oura import wire_client


PROFILE = {"id": "account-a"}
BAD = {"day": DAY}


def _night(ident, start, hours, hrv, *, period_type="long_sleep"):
    return doc(ident, type=period_type, bedtime_start=start, total_sleep_duration=hours * 3600,
               average_hrv=hrv, hrv={"interval": 300, "timestamp": start, "items": [hrv]})


def _read(samples, vault, collection, records):
    scope = "daily" if collection == "sleep" else collection
    result = sync(wire_client(personal_info=PROFILE, **{collection: records}), samples, vault,
                  scopes=["personal", scope], days=3)
    assert result.status == "succeeded"
    assert result.counts["documents_skipped"] == int(BAD in records)


def _assert_night(samples, hours, hrv):
    metrics = values(samples)
    assert metrics["sleep_hours"] == hours
    assert metrics["hrv_rmssd_sleep"] == hrv
    assert [value for (value,) in samples.execute(
        "SELECT value FROM sample WHERE type='oura:hrv_rmssd' AND local_day=?", (DAY,))] == [hrv]


def test_partial_reissued_sleep_replaces_intervals_and_hrv(samples, vault):
    original = _night("p1", "2024-03-09T23:00:00Z", 8, 40)
    _read(samples, vault, "sleep", [original])
    _assert_night(samples, 8, 40)
    reissued = _night("p1-reissued", "2024-03-09T23:30:00Z", 8, 55)
    _read(samples, vault, "sleep", [reissued, BAD])
    _assert_night(samples, 8, 55)


def test_partial_nap_does_not_restore_deleted_main_period(samples, vault):
    original = _night("p1", "2024-03-09T23:00:00Z", 8, 40)
    _read(samples, vault, "sleep", [original])
    _assert_night(samples, 8, 40)
    _read(samples, vault, "sleep", [])
    assert "sleep_hours" not in values(samples)
    assert "hrv_rmssd_sleep" not in values(samples)
    nap = _night("nap", f"{DAY}T09:00:00Z", 0.5, 70, period_type="sleep")
    _read(samples, vault, "sleep", [nap, BAD])
    _assert_night(samples, 0.5, 70)


def test_partial_session_totals_exclude_deleted_events(samples, vault):
    def session(ident, hour, minutes):
        return doc(ident, start_datetime=f"{DAY}T{hour:02d}:00:00Z", end_datetime=f"{DAY}T{hour:02d}:{minutes:02d}:00Z")

    def totals():
        metrics = values(samples)
        return metrics["session_minutes"], metrics["session_count"]

    s1, s2, s3 = session("s1", 8, 30), session("s2", 9, 45), session("s3", 10, 10)
    _read(samples, vault, "session", [s1, s2])
    assert totals() == (75, 2)
    _read(samples, vault, "session", [s1])
    assert totals() == (30, 1)
    _read(samples, vault, "session", [s1, s3, BAD])
    assert totals() == (40, 2)
