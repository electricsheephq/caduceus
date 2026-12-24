"""A withdrawal removes its own result and no other hospital's. All data is invented."""
import pytest

from tests.test_records_truth import chart, lab  # noqa: F401  (chart is a fixture)
from tests.test_records_withdrawn import GONE, dated, values

URL = "https://one.example"
POTASSIUM = lab(4.1, "2823-3", rid="1", unit="mmol/L", name="Potassium")


def potassium(chart):
    return [p["value"] for p in chart.ask("potassium").get("points", [])]


def patient(result, reference):
    return {**result, "subject": {"reference": reference}}


def pressure(**extra):
    part = lambda code, name, value: {"code": {"coding": [{"system": "http://loinc.org", "code": code, "display": name}]},
                                      **({} if value is None else {"valueQuantity": {"value": value, "unit": "mmHg"}})}
    return {"resourceType": "Observation", "id": "bp", "status": "final", "effectiveDateTime": "2025-01-02",
            "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9", "display": "Blood pressure panel"}]},
            "component": [part("8480-6", "Systolic blood pressure", 120), part("8462-4", "Diastolic blood pressure", 80)], **extra}


# Another hospital's result with the same short id

def test_withdrawing_glucose_leaves_another_hospitals_potassium(chart):
    chart(POTASSIUM)
    chart(lab(250, rid="1"))
    chart(lab(250, rid="1", **GONE))
    assert potassium(chart) == [4.1] and values(chart) == []


def test_withdrawing_one_patients_result_leaves_another_hospitals(chart):
    chart(patient(lab(95, rid="1"), "Patient/77"))
    chart(patient(lab(250, rid="1", **GONE), "Patient/5"))
    assert values(chart) == [95]


@pytest.mark.parametrize("old,new", [("Patient/5", "https://one.example/Patient/5"), ("urn:uuid:a", "urn:uuid:b"), ("Patient/5", None)])
def test_one_patient_written_in_two_ways_does_not_stop_a_withdrawal(chart, old, new):
    chart(patient(lab(250), old))
    chart(patient(lab(250, **GONE), new) if new else lab(250, **GONE))
    assert values(chart) == []


# In doubt the withdrawal counts

@pytest.mark.parametrize("code", [{"coding": [{"system": "urn:local", "code": "GLU"}]}, {"text": "Blood sugar"}, {}, None, "x"])
def test_a_test_named_in_another_way_is_still_withdrawn(chart, code):
    chart(lab(250))
    chart({**lab(250, **GONE), "code": code})
    assert values(chart) == []


def test_a_new_code_for_the_same_name_is_still_withdrawn(chart):
    chart(lab(250))
    chart(lab(250, "2339-0", **GONE))
    assert values(chart) == []


@pytest.mark.parametrize("without", [(), ("component",)])
def test_a_withdrawn_panel_takes_its_parts_along(chart, without):
    chart(pressure())
    chart({k: v for k, v in pressure(**GONE).items() if k not in without})
    assert not chart.ask("systolic blood pressure").get("points") and not chart.ask("diastolic blood pressure").get("points")


# The withdrawal writes the time in another way

@pytest.mark.parametrize("base", [None, URL])
@pytest.mark.parametrize("stored,sent", [("2025-01-02T08:00:00Z", "2025-01-02"), ("2025-01-02", "2025-01-02T08:00:00Z"),
                                         ("2025-01-02T23:30:00-05:00", "2025-01-02")])
def test_a_day_matches_a_time_on_that_day(chart, base, stored, sent):
    chart(lab(250, when=stored), base=base)
    chart(lab(250, when=sent, **GONE), base=base)
    assert values(chart) == []


def test_another_day_is_another_result(chart):
    chart(lab(250, when="2025-01-03T08:00:00Z"))
    chart(lab(250, when="2025-01-02", **GONE))
    assert values(chart) == [250]


def only_issued(result, issued="2025-01-09T10:00:00Z"):
    return {**{k: v for k, v in result.items() if k != "effectiveDateTime"}, "issued": issued}


def test_a_withdrawal_with_only_an_issue_date_needs_the_same_value(chart):
    chart(lab(250), lab(95, when="2025-04-04"))
    chart(only_issued(lab(250, **GONE)))
    assert values(chart) == [95]


def test_an_address_names_the_record_whatever_the_time(chart):
    chart(lab(250), lab(95, rid="o2"), base=URL)
    chart(only_issued({k: v for k, v in lab(250, **GONE).items() if k != "valueQuantity"}), base=URL)
    assert values(chart) == [95]


# An older withdrawal and a newer version

@pytest.mark.parametrize("base", [None, URL])
def test_an_older_withdrawal_leaves_a_newer_version(chart, base):
    chart(dated(lab(120), 7), base=base)
    chart(dated(lab(250, **GONE), 5), base=base)
    assert values(chart) == [120]
    chart(dated(lab(250), 3), lab(90, rid="o2", when="2025-03-01"), base=base)
    assert values(chart) == [90, 120]


def test_a_newer_withdrawal_removes_an_older_version(chart):
    chart(dated(lab(120), 5))
    chart(dated(lab(120, **GONE), 7))
    assert values(chart) == []


@pytest.mark.parametrize("broken", [{"component": "x"}, {"component": [None, {"code": 7}]}, {"subject": "x"}, {"subject": {"reference": 7}},
                                    {"valueQuantity": "x"}, {"effectivePeriod": "x"}, {"meta": "x"}])
def test_an_unreadable_withdrawal_still_counts(chart, broken):
    chart(lab(250), lab(4.0, "2823-3", rid="k", unit="mmol/L", name="Potassium"))
    chart({**lab(250, **GONE), **broken}, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90] and potassium(chart) == [4.0]


# The later date counts before the status

@pytest.mark.parametrize("older,newer", [("corrected", "final"), ("final", "preliminary"), ("corrected", "preliminary"), ("final", "corrected")])
@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("field", ["lastUpdated", "issued"])
def test_the_version_with_the_later_date_is_shown(chart, older, newer, newest_first, field):
    def version(value, status, day):
        result = lab(value, status=status)
        return dated(result, day) if field == "lastUpdated" else {**result, "issued": f"2025-02-{day:02d}T08:00:00Z"}
    files = [version(250, older, 3), version(120, newer, 4)]
    for result in reversed(files) if newest_first else files:
        chart(result)
    assert values(chart) == [120]


@pytest.mark.parametrize("dates", [(None, None), (3, None), (None, 3), (3, 3)])
def test_without_two_different_dates_a_correction_counts(chart, dates):
    old, new = lab(250), lab(120, status="corrected")
    chart(dated(new, dates[1]) if dates[1] else new)
    chart(dated(old, dates[0]) if dates[0] else old)
    assert values(chart) == [120]


@pytest.mark.parametrize("newest_first", [False, True])
def test_of_two_corrections_the_later_one_counts(chart, newest_first):
    files = [dated(lab(250), 3), dated(lab(130, status="corrected"), 4), dated(lab(120, status="corrected"), 5)]
    for result in reversed(files) if newest_first else files:
        chart(result)
    assert values(chart) == [120]


def test_another_hospitals_dates_say_nothing_about_a_correction(chart):
    """Two records share one entry; the correction of one is not older because the other was written later."""
    chart(dated(lab(100, rid="b"), 9), dated(lab(100, rid="a"), 3))
    chart(dated(lab(110, rid="a", status="corrected"), 5))
    assert 110 in values(chart)
