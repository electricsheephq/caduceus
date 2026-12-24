"""A withdrawal removes its own result and no other hospital's. All data is invented."""
import pytest

from tests.test_records_truth import chart, lab  # noqa: F401  (chart is a fixture)
from tests.test_records_withdrawn import GONE, dated, other, values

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


@pytest.mark.parametrize("reference", ["Patient/5", "https://one.example/Patient/5", "Patient/5/_history/2"])
def test_withdrawing_one_patients_result_leaves_another_hospitals(chart, reference):
    chart(patient(lab(95, rid="1"), "Patient/77"))
    chart(patient(lab(250, rid="1", **GONE), reference))
    assert values(chart) == [95]


@pytest.mark.parametrize("old,new", [("Patient/5", "https://one.example/Patient/5"), ("urn:uuid:a", "urn:uuid:b"), ("Patient/5", None),
                                     ("Patient/5", "Patient/5/_history/2"), ("Patient/5", ["Patient/7"]), ("Patient/5", {"a": 1}), ("Patient/5", 7), ("Patient/5", "Patient/5\n")])
def test_one_patient_written_in_two_ways_does_not_stop_a_withdrawal(chart, old, new):
    chart(patient(lab(250), old))
    chart(patient(lab(250, **GONE), new) if new else lab(250, **GONE))
    assert values(chart) == []


@pytest.mark.parametrize("stays", [True, False])
def test_what_stays_is_not_remembered_as_withdrawn(chart, stays):
    chart(POTASSIUM)
    chart(lab(250, rid="1", **GONE))
    chart(POTASSIUM if stays else lab(250, rid="1"), other(1))
    assert potassium(chart) == [4.1] and values(chart) == [81]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_one_result_that_two_hospitals_state_goes_when_both_withdraw_it(chart, order):
    """Both state 100 at the same time: one entry, which keeps only the first one's record."""
    of = {"a": patient(lab(100, rid="a"), "Patient/5"), "b": patient(lab(100, rid="b"), "Patient/77")}
    chart(of["a"], of["b"])
    chart({**of[order[0]], **GONE})
    assert values(chart) == [100]
    chart({**of[order[1]], **GONE})
    assert values(chart) == []


# An address names one record, whatever else changed

def test_a_result_with_an_address_is_withdrawn_whatever_the_test_or_patient(chart):
    chart(patient(lab(250), "Patient/5"), base=URL)
    chart(patient(lab(120, "GLU", name="Blood sugar", **GONE), "Patient/7"), base=URL)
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


def test_the_same_value_under_a_new_code_and_name_is_still_withdrawn(chart):
    chart(lab(250))
    chart(lab(250, "2339-0", name="Glucose in Blood", **GONE))
    assert values(chart) == []


@pytest.mark.parametrize("words", [None, "Entered in error"])
def test_a_withdrawal_without_a_value_is_no_proof_of_another_hospital(chart, words):
    gone = lab(250, "2339-0", name="Glucose in Blood", **GONE)
    del gone["valueQuantity"]
    chart(lab(250))
    chart({**gone, "valueString": words} if words else gone)
    assert values(chart) == []


@pytest.mark.parametrize("system", [None, "", " "])
def test_codes_without_a_coding_system_prove_nothing(chart, system):
    old, gone = lab(250), lab(120, "GLU", name="Blood sugar", **GONE)
    old["code"]["coding"][0]["system"] = gone["code"]["coding"][0]["system"] = system
    chart(old)
    chart(gone)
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


@pytest.mark.parametrize("sent", ["2025-01-02", "2025-01", "2025"])
def test_another_day_is_another_result(chart, sent):
    chart(lab(250, when="2025-01-03T08:00:00Z"))
    chart(lab(250, when=sent, **GONE))
    assert values(chart) == [250]


def test_a_withdrawal_that_gives_only_the_day_takes_only_the_value_it_names(chart):
    chart(lab(250, when="2025-01-02T08:00:00Z"), lab(99, when="2025-01-02T18:00:00Z"))
    chart(lab(250, when="2025-01-02", **GONE))
    chart(lab(250, when="2025-01-02T08:00:00Z"), lab(99, when="2025-01-02T18:00:00Z"), other(1))
    assert values(chart) == [81, 99]


def only_issued(result, issued="2025-01-09T10:00:00Z"):
    return {**{k: v for k, v in result.items() if k != "effectiveDateTime"}, "issued": issued}


def test_a_withdrawal_with_only_an_issue_date_needs_the_same_value(chart):
    chart(lab(250), lab(95, when="2025-04-04"))
    chart(only_issued(lab(250, **GONE)))
    assert values(chart) == [95]


@pytest.mark.parametrize("written,left", [(5, [250]), (9, [])])
@pytest.mark.parametrize("base", [None, URL])
@pytest.mark.parametrize("only", ["day", "issue date"])
def test_a_withdrawal_without_the_time_leaves_a_newer_version(chart, only, base, written, left):
    if only == "day":
        result, gone = dated(lab(250, when="2025-01-02T08:00:00Z"), 7), dated(lab(250, when="2025-01-02", **GONE), written)
    else:
        result, gone = {**lab(250), "issued": "2025-02-07"}, only_issued(lab(250, **GONE), f"2025-02-{written:02d}")
    chart(result, base=base)
    chart(gone, base=base)
    assert values(chart) == left


def test_the_date_of_another_hospitals_record_says_nothing(chart):
    """Both state 100 at the same time: one entry, which keeps only the first one's record and date."""
    chart(dated(lab(100, rid="a", when="2025-01-02T08:00:00Z"), 9), dated(lab(100, rid="b", when="2025-01-02T08:00:00Z"), 3))
    chart(dated(lab(100, rid="b", when="2025-01-02", **GONE), 5))
    assert values(chart) == [100]
    chart(dated(lab(100, rid="a", when="2025-01-02", **GONE), 11))
    assert values(chart) == []


@pytest.mark.parametrize("broken", [{"component": "x"}, {"component": [None, {"code": 7}]}, {"subject": "x"}, {"subject": {"reference": 7}},
                                    {"valueQuantity": "x"}, {"effectivePeriod": "x"}, {"meta": "x"}])
def test_an_unreadable_withdrawal_still_counts(chart, broken):
    chart(lab(250), lab(4.0, "2823-3", rid="k", unit="mmol/L", name="Potassium"))
    chart({**lab(250, **GONE), **broken}, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90] and potassium(chart) == [4.0]
