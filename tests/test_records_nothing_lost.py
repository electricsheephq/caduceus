"""What a hospital file holds is in the answer, or the answer says that something was left out."""
import copy
import json

import pytest

from caduceus import ops
from caduceus.core.db import open_vault
from caduceus.health.fhir import same_unit
from tests.test_records_truth import CREATININE, GLUCOSE, chart, lab  # noqa: F401  (chart is a fixture)


def sent(field, value, *, name="ANA titer", code="5048-4", rid="o1", when="2025-01-02", **extra):
    """One invented result whose value is not a quantity."""
    result = lab(1, code, name=name, rid=rid, when=when, **extra)
    del result["valueQuantity"]
    return {**result, field: value}


def shown(answer):
    """Each result once: one without a number is listed among the unplotted ones as well."""
    points = answer["points"]
    return [(p["value"], p["value_text"], p["unit"]) for p in points + [p for p in answer.get("unplotted_points", ()) if p not in points]]


# 1. Values that are not a quantity

QUANTITY = {"value": 5, "unit": "mg"}


@pytest.mark.parametrize(("field", "value", "number", "words"), [
    ("valueInteger", 7, 7, None), ("valueInteger", 0, 0, None),
    ("valueRatio", {"numerator": {"value": 1}, "denominator": {"value": 80}}, None, "1:80"),
    ("valueRatio", {"numerator": QUANTITY, "denominator": {"value": 2, "unit": "mL"}}, None, "5 mg / 2 mL"),
    ("valueRange", {"low": {"value": 3}, "high": {"value": 5}}, None, "3 to 5"),
    ("valueRange", {"low": {"value": 100, "unit": "/uL"}}, None, "at least 100 /uL"),
    ("valueRange", {"high": {"value": 5}}, None, "at most 5"),
    ("valueBoolean", True, None, "yes"), ("valueBoolean", False, None, "no"),
    ("valueDateTime", "2025-01-01", None, "2025-01-01"),
    ("valueInteger", True, None, None), ("valueInteger", "7", None, None), ("valueRatio", {"numerator": {"value": 1}}, None, None),
    ("valueRatio", "1:80", None, None), ("valueRange", {}, None, None), ("valueBoolean", "yes", None, None)])
def test_a_value_that_is_no_quantity_is_in_the_answer(chart, field, value, number, words):
    chart(sent(field, value))
    assert shown(chart.ask("5048-4")) == [(number, words, None)]
    series = chart.trend(op="metrics")["clinical_series"]
    assert [s["numeric"] for s in series if s["code"] == "5048-4"] == [int(number is not None)]


def test_a_titer_is_printed_and_named_in_the_brief(chart):
    ratio = {"numerator": {"value": 1}, "denominator": {"value": 80}}
    chart(sent("valueRatio", ratio, code=None))
    assert "ANA titer" in chart.page(specialty="endocrinology")
    chart(sent("valueInteger", 96, name="Glucose", code=GLUCOSE, rid="o2"))
    assert "2025-01-02 96" in chart.page()


def test_a_part_of_a_panel_keeps_its_own_value(chart):
    panel = sent("valueInteger", 0, name="Panel", code="1-8")
    del panel["valueInteger"]
    chart({**panel, "component": [{"code": {"text": name}, "valueInteger": n} for name, n in (("Pain", 3), ("Nausea", 8))]})
    assert shown(chart.ask("Pain")) == [(3, None, None)] and shown(chart.ask("Nausea")) == [(8, None, None)]


# 2. Two of them at one time, and a vault from before

def test_two_different_whole_numbers_of_one_day_are_both_kept(chart):
    three, eight = (sent("valueInteger", n, name="Pain score", code="72514-3", rid=f"o{n}") for n in (3, 8))
    for _ in range(2):  # the second export repeats both, in the other order
        chart(three, eight)
        chart(eight, three)
        assert sorted(v for v, _, _ in shown(chart.ask("72514-3"))) == [3, 8]


def test_the_same_value_from_two_hospitals_is_one_result(chart):
    when = "2025-01-02T08:00:00Z"
    chart(sent("valueInteger", 3, rid="a", when=when), base="https://one.example")
    chart(sent("valueInteger", 3, rid="b", when=when), base="https://two.example")
    assert shown(chart.ask("5048-4")) == [(3, None, None)]


def test_a_result_stored_before_is_shown_and_not_doubled(chart):
    """Its row has no value and the old key. That stays so: a new export finds the same row."""
    chart(sent("valueInteger", 7))
    with open_vault() as vault:
        before = [tuple(row) for row in vault.execute("SELECT id,value_num,value_text,dedupe_key FROM observation")]
    assert [row[1:3] for row in before] == [(None, None)]
    chart(sent("valueInteger", 7), lab(90))
    with open_vault() as vault:
        assert [tuple(row) for row in vault.execute("SELECT id,value_num,value_text,dedupe_key FROM observation WHERE code='5048-4'")] == before
    assert shown(chart.ask("5048-4")) == [(7, None, None)]


@pytest.mark.parametrize("again", [False, True])
def test_a_corrected_whole_number_replaces_the_first(chart, again):
    first, fixed = sent("valueInteger", 7), sent("valueInteger", 9, status="corrected")
    chart(first)
    chart(fixed)
    if again:
        chart(first, lab(90, rid="o9"))
    assert shown(chart.ask("5048-4")) == [(9, None, None)]
    chart({**copy.deepcopy(fixed), "status": "entered-in-error"})
    assert shown(chart.ask("5048-4")) == []


# 3. One unit, two spellings

def test_one_unit_in_two_spellings_is_one_series(chart):
    chart(*(lab(90 + i, rid=f"o{i}", when=f"2025-01-0{i}", unit=unit) for i, unit in enumerate(("mg/dL", "mg/dL", "MG/DL", "mg/dl"), 1)))
    answer = chart.ask("glucose")
    assert shown(answer) == [(n, None, "mg/dL") for n in (91, 92, 93, 94)] and answer["other_units"] == {}
    assert [p.get("unit_normalized_from") for p in answer["points"]] == [None, None, "MG/DL", "mg/dl"]


def test_one_draw_sent_in_two_spellings_counts_once(chart):
    when = "2025-01-02T08:00:00Z"
    chart(lab(90, rid="a", when=when), base="https://one.example")
    chart(lab(90, rid="b", when=when, unit="MG/DL"), base="https://two.example")
    assert len(shown(chart.ask("glucose"))) == 1


def test_a_range_in_the_other_spelling_is_still_the_range(chart):
    chart(lab(1.1, CREATININE, unit="MG/DL", name="Creatinine",
              referenceRange=[{"low": {"value": 0.6, "unit": "mg/dL"}, "high": {"value": 1.2, "unit": "mg/dL"}}]))
    [point] = chart.ask(CREATININE)["points"]
    assert point["reference_range"] == {"low": 0.6, "high": 1.2} and "reference_range_mismatch" not in point


def test_glucose_in_capital_mmol_is_converted(chart):
    chart(lab(5.0, unit="MMOL/L"))
    [point] = chart.ask("glucose")["points"]
    assert point["unit"] == "mg/dL" and point["value"] == pytest.approx(90.08)


@pytest.mark.parametrize(("one", "other", "same"), [
    ("mg/dL", "MG/DL", True), ("ug/L", "\u00b5g/L", True), ("ug/L", "\u03bcG/L", True), ("mcg/dL", "UG/DL", True), ("gm/dL", "g/dL", True),
    ("MMOL/L", "mmol/L", True), ("K/uL", "K/UL", True), ("fL", "FL", True), ("U/L", "u/l", True), ("mg / dL", "mg/dL", True),
    ("mU/L", "MU/L", False), ("mIU/mL", "MIU/ML", False), ("G/L", "g/L", False), ("M/uL", "m/uL", False),
    ("mg/dL", "ug/dL", False), ("mg/dL", "mg/L", False), ("mmol/L", "umol/L", False), ("10*3/uL", "10*6/uL", False), ("%", "", False)])
def test_only_spellings_that_cannot_change_the_size_are_one_unit(one, other, same):
    assert (same_unit(one) == same_unit(other)) is same


# 4. Left out, and said so

ALLERGY = {"resourceType": "AllergyIntolerance", "id": "a1", "code": {"text": "Penicillin"}}
VERIFICATION = "http://terminology.hl7.org/CodeSystem/allergyintolerance-verification"


def allergy(status):
    return {**ALLERGY, "verificationStatus": {"coding": [{"system": VERIFICATION, "code": status}]}}


@pytest.mark.parametrize("status", ["refuted", "entered-in-error"])
def test_a_ruled_out_allergy_leaves_a_sentence_but_no_entry(chart, status):
    chart(allergy(status), {"resourceType": "MedicationStatement", "id": "m1", "status": "active", "effectiveDateTime": "2025-01-02",
                            "medicationCodeableConcept": {"text": "penicillin V 500 mg"}})
    answer = ops.search_tool(chart.ctx, {"kinds": ["allergy"]})
    assert answer["results"] == [] and "at least one allergy entry marked as ruled out or entered in error" in answer["note"]
    assert "enicillin" not in answer["note"] and "safe" not in answer["note"]
    page = chart.page()
    assert "at least one allergy entry marked as ruled out" in page and "On both lists" not in page
    assert "That doesn't mean there are none." in page
    assert "ruled out" not in ops.search_tool(chart.ctx, {"kinds": ["procedure"]})["note"]


def test_a_current_allergy_brings_no_such_sentence(chart):
    chart(allergy("confirmed"))
    assert "ruled out" not in json.dumps(ops.search_tool(chart.ctx, {"kinds": ["allergy"]})) + chart.page()


def test_a_withdrawn_result_is_mentioned_when_nothing_is_found(chart):
    chart(lab(161, "2951-2", unit="mmol/L", name="Sodium", status="entered-in-error"), lab(90, rid="o2"))
    assert "at least one result marked as cancelled or entered in error" in chart.ask("sodium")["note"]
    assert "161" not in json.dumps(chart.ask("sodium"))
    assert "cancelled" not in json.dumps(chart.ask("glucose"))


# 5. Codes that only look standard

@pytest.mark.parametrize("code", ["2024-LAB-1", "30A1C-2"])
def test_a_local_code_that_looks_standard_is_named_in_a_specialty_brief(chart, code):
    result = lab(5, code, unit="U", name="House test")
    result["code"]["coding"][0]["system"] = "urn:clinic"
    chart(result)
    assert "On file without a standard code" in (page := chart.page(specialty="endocrinology")) and "House test" in page
