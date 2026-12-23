"""A lab value, range or medication in an answer or the brief is what the record says, or the answer says what differs."""
import html
import json
import re
import sqlite3
import zipfile
from datetime import date, timedelta
from pathlib import Path

import pytest

from caduceus import ops

LOINC = "http://loinc.org"
A1C, GLUCOSE, TSH, CREATININE = "4548-4", "2345-7", "3016-3", "2160-0"


def lab(value, code=GLUCOSE, when="2025-01-02", unit="mg/dL", name="Glucose", rid="o1", status="final", **extra):
    """One invented result; a value such as "<9.1" is sent as a quantity with a comparator."""
    quantity = {"value": value, "unit": unit}
    if isinstance(value, str):
        quantity = {"value": json.loads(value[1:]), "comparator": value[0], "unit": unit}
    return {"resourceType": "Observation", "id": rid, "status": status, "effectiveDateTime": when,
            "category": [{"coding": [{"code": "laboratory"}]}], "valueQuantity": quantity,
            "code": {"text": name, **({"coding": [{"system": LOINC, "code": code}]} if code else {})}, **extra}


@pytest.fixture
def chart(fake_ctx, tmp_path):
    """Import invented records, then ask through the public tools."""
    files = []

    def load(*resources, base=None, status="succeeded"):
        entries = [{"resource": r, **({"fullUrl": f"{base}/{r['resourceType']}/{r['id']}"} if base else {})} for r in resources]
        path = tmp_path / f"{len(files)}.json"
        files.append(path)
        path.write_text(json.dumps({"resourceType": "Bundle", "id": path.stem, "type": "collection", "entry": entries}))
        reply = ops.capture_tool(fake_ctx, {"op": "import", "path": str(path)})
        assert reply["status"] == status, reply
        return reply

    def page(raw=False, **args):
        text = Path(ops.capture_tool(fake_ctx, {"op": "brief", **args})["path"]).read_text(encoding="utf-8")
        return text if raw else " ".join(html.unescape(re.sub("<[^>]+>", " ", re.sub("(?s)<(style|svg).*?</\\1>", " ", text))).split())

    load.ask = lambda name, **window: ops.trend_tool(fake_ctx, {"op": "labs", "lab": name, **window})
    load.values = lambda name: [p["value"] for p in load.ask(name)["points"]]
    load.trend = lambda **args: ops.trend_tool(fake_ctx, args)
    load.page, load.ctx, load.tmp = page, fake_ctx, tmp_path
    return load


# 1. As recorded

@pytest.mark.parametrize(("value", "printed"), [
    (0.004, "0.004"), (0.068, "0.068"), (2.345, "2.345"), (0.00001, "0.00001"), (168.0, "168"), (12345.5, "12,345.5"), (0, "0")])
def test_the_brief_prints_a_result_and_its_range_as_recorded(chart, value, printed):
    chart(lab(value, TSH, unit="mIU/L", name="TSH", referenceRange=[{"low": {"value": 0.004}, "high": {"value": 4.125}}]))
    assert f"2025-01-02 {printed} mIU/L 0.004 to 4.125" in chart.page(specialty="endocrinology")
    assert chart.values("TSH") == [value]


def test_a_converted_result_is_rounded_and_says_so(chart):
    chart(lab(53, A1C, unit="mmol/mol", name="Hemoglobin A1c"))
    page = chart.page()
    assert "2025-01-02 7 % " in page and "1 result was converted from mmol/mol" in page


def test_no_chart_axis_says_zero_for_a_small_result(chart):
    chart(lab(0.004, TSH, "2025-01-02", "mIU/L", "TSH"), lab(0.006, TSH, "2025-02-02", "mIU/L", "TSH"))
    assert "<svg" not in chart.page(raw=True, specialty="endocrinology")
    chart(lab(2.1, TSH, "2025-03-02", "mIU/L", "TSH"))
    assert "<svg" in chart.page(raw=True, specialty="endocrinology")


@pytest.mark.parametrize("specialty", ["general", "endocrinology"])
def test_a_result_with_a_sign_keeps_it_and_is_never_a_number(chart, specialty):
    chart(lab(9, A1C, "2025-01-02", "%", "HbA1c"), lab(">14", A1C, "2025-03-02", "%", "HbA1c"),
          lab("<9.1", A1C, "2025-04-02", "%", "HbA1c"), lab(8, A1C, "2025-05-02", "%", "HbA1c"))
    page = chart.page(specialty=specialty)
    assert "2025-01-02 9 % 2025-03-02 >14 % 2025-04-02 <9.1 % 2025-05-02 8 %" in page
    reply = chart.ask("HbA1c")
    assert [(p["value"], p["value_text"]) for p in reply["points"]] == [(9, None), (None, ">14"), (None, "<9.1"), (8, None)]
    plan = next(a for a in ops.capture_tool(chart.ctx, {"op": "session_plan"})["areas"] if a["key"] == "own_numbers")
    assert plan["items"][0]["numeric"] == 2


# 2. The same record, a newer copy

A, B = "https://a.example/fhir", "https://b.example/fhir"
OLD, NEW = {"meta": {"lastUpdated": "2025-01-03T08:00:00Z"}}, {"meta": {"lastUpdated": "2025-01-03T09:30:00+01:00"}}


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("base", [A, None])
@pytest.mark.parametrize(("old", "new"), [
    (lab(99, status="preliminary"), lab(89)),
    (lab(99, **OLD), lab(89, **NEW)),
    (lab(99, issued="2025-01-02T10:00:00Z"), lab(89, issued="2025-01-02T12:00:00Z")),
    (lab(99, status="preliminary"), lab(99, referenceRange=[{"high": {"value": 90}}])),
], ids=["preliminary-final", "version", "issued", "same-value"])
def test_the_newer_copy_of_a_record_replaces_the_older(chart, base, old, new, newest_first):
    for resource in (new, old) if newest_first else (old, new):
        chart(resource, base=base)
    reply = chart.ask("glucose")
    assert [(p["value"], p["status"], p["reference_range"]["high"]) for p in reply["points"]] == [
        (new["valueQuantity"]["value"], "final", 90 if "referenceRange" in new else None)]
    assert len(ops.search_tool(chart.ctx, {"kinds": ["observation"]})["results"]) == 1


def test_versions_that_do_not_say_which_is_newer_are_both_shown(chart):
    chart(lab(99), base=A)
    chart(lab(89), base=A)
    assert sorted(chart.values("glucose")) == [89, 99]


def test_another_hospital_keeps_its_copy_of_a_replaced_result(chart):
    chart(lab(99, status="preliminary"), base=A)
    chart(lab(99, rid="o2"), base=B)
    chart(lab(89), base=A)
    assert sorted(chart.values("glucose")) == [89, 99]


@pytest.mark.parametrize(("base", "order"), [(A, (0, 1)), (A, (1, 0)), (None, (0, 1))])
def test_a_correction_that_moves_the_date_leaves_no_old_result(chart, base, order):
    files = [lab(99, when="2025-01-02"), lab(99, when="2025-01-12", status="corrected")]
    for i in order:
        chart(files[i], base=base)
    assert [p["date"] for p in chart.ask("glucose")["points"]] == ["2025-01-12"]
    chart(lab(99, when="2025-01-12", status="entered-in-error"), base=base)
    assert chart.ask("glucose")["points"] == []  # and the old one doesn't return


def test_a_bare_id_used_by_two_hospitals_keeps_both_results(chart):
    chart(lab(99, when="2025-01-02", subject={"reference": "Patient/a"}, **OLD))
    chart(lab(120, when="2025-01-12", status="corrected", subject={"reference": "Patient/b"}, **NEW))
    assert chart.values("glucose") == [99, 120]


def test_records_stored_before_this_version_are_read_the_same_way(chart, vault):
    chart(lab(99, rid="o1", status="preliminary"), lab(89, rid="o2"), base=A)
    vault.execute("UPDATE observation SET raw_json=replace(raw_json,'/o2','/o1')")
    vault.commit()
    assert chart.values("glucose") == [89]
    assert ops.trend_tool(chart.ctx, {"op": "metrics"})["clinical_series"][0]["count"] == 1


@pytest.mark.parametrize("swap", [False, True])
def test_one_draw_written_two_ways_is_one_result(chart, swap):
    files = [(lab(99, when="2025-01-03T01:30:00.000Z"), B), (lab(99, when="2025-01-02T20:30:00-05:00"), A)]
    for resource, base in files[::-1] if swap else files:
        chart(resource, base=base)
    chart(lab(99, when="2025-01-03T01:30:00+00:00"), base="https://c.example/fhir")
    assert [p["date"] for p in chart.ask("glucose")["points"]] == ["2025-01-02T20:30:00-05:00"]  # the patient's own day
    assert "2025-01-02 99 mg/dL" in chart.page()


def test_results_are_ordered_by_instant(chart):
    chart(lab(100, when="2023-06-06T08:05:00+09:00"), lab(90, when="2023-06-06T02:05:00Z", rid="o2"))
    assert chart.values("glucose") == [100, 90]
    plan = next(a for a in ops.capture_tool(chart.ctx, {"op": "session_plan"})["areas"] if a["key"] == "own_numbers")
    assert plan["items"][0]["value"] == 90
    assert plan["items"][0]["last"] == "2023-06-06T02:05:00Z"


def test_a_time_in_utc_is_printed_as_utc(chart):
    chart(lab(101, when="2025-01-02T23:10:00-05:00"), lab(102, when="2025-01-04T01:10:00Z", rid="o2"),
          lab(103, when="2025-02-01", rid="o3"), lab(104, when="2025-03", rid="o4"))
    page = chart.page()
    assert "2025-01-02 101 mg/dL 2025-01-04 01:10 UTC 102 mg/dL 2025-02-01 103 mg/dL 2025-03 104 mg/dL" in page


def test_coverage_counts_results_with_only_a_month_or_a_year(chart):
    chart(lab(99, when="2022-08"), lab(98, when="2021", rid="o2"), lab(97, when="2023-01-05", rid="o3"))
    coverage = chart.ask("glucose")["coverage"]
    assert coverage["results_without_day"] == {"count": 2, "first": "2021", "last": "2022-08"}
    assert (coverage["first_day"], coverage["days_with_data"]) == ("2023-01-05", 1)


# 3. One odd field doesn't stop a file

def test_an_older_interpretation_and_range_object_are_read(chart):
    reply = chart(lab(99, interpretation={"coding": [{"code": "H", "display": "High"}]}, referenceRange={"high": {"value": 90}}))
    assert reply["warnings"] == []
    point = chart.ask("glucose")["points"][0]
    assert (point["interpretation"], point["reference_range"]["high"]) == ("High", 90)


@pytest.mark.parametrize("odd", [
    lab(99, rid="odd", valueQuantity=[7]), {**lab(99, rid="odd"), "code": "Glucose"}, lab(99, rid="odd", component=[{"code": {"text": "Part"}, "valueQuantity": {"value": 1}}, None]),
    lab(99, rid="odd", valueString={"a": 1}, valueQuantity=None),
    {"resourceType": "Condition", "id": "odd", "onsetDateTime": "2024", "code": ["x"]},
    {"resourceType": "MedicationRequest", "id": "odd", "status": "active", "authoredOn": "2024-01-02",
     "medicationCodeableConcept": ["x"]},
], ids=["quantity", "code", "component", "text", "condition", "medication"])
def test_a_malformed_record_is_skipped_and_counted_and_the_rest_is_read(chart, odd):
    reply = chart(lab(98, rid="before"), odd, lab(97, rid="after", when="2025-02-02"))
    assert reply["counts"][f"skipped:{odd['resourceType']}:unreadable"] == 1 and reply["counts"]["observation"] == 2
    assert reply["counts"]["observation_by_category"] == {"laboratory": 2}  # nothing half-read is kept or counted
    assert reply["warnings"] == [f"{odd['resourceType']}: skipped 1 resource(s) (could not be read)"]
    assert chart.values("glucose") == [98, 97]


def test_an_entry_that_is_no_record_is_counted_and_a_locked_database_still_fails(chart, vault, monkeypatch):
    from caduceus.health import fhir

    counts = fhir.ingest(vault, {"resourceType": "Bundle", "entry": [{"resource": None}, {"resource": lab(98)}]}, None)
    assert counts["ignored_by_type"] == {"other": 1} and counts["observation"] == 1
    monkeypatch.setattr(fhir, "_observations", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):
        fhir.ingest(vault, lab(97), None)


# 4. Medications

def order(rid, day, status="active", name="Ozempic 0.5 mg/dose pen", reference=False, **extra):
    named = {"medicationReference": {"reference": "Medication/m", "display": name}} if reference else {
        "medicationCodeableConcept": {"text": name}}
    return {"resourceType": "MedicationRequest", "id": rid, "status": status, "authoredOn": day, **named, **extra}


def weigh(chart, *days, records=(), name="export.zip", status="succeeded"):
    """An invented Apple Health export: one weight a day, and files for its clinical-records folder."""
    rows = "".join(f'<Record type="HKQuantityTypeIdentifierBodyMass" sourceName="Scale" unit="kg" value="80" '
                   f'startDate="{day} 07:00:00 +0000" endDate="{day} 07:00:00 +0000"/>' for day in days)
    path = chart.tmp / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("apple_health_export/export.xml", f'<?xml version="1.0"?>\n<HealthData>{rows}</HealthData>')
        for i, text in enumerate(records):
            archive.writestr(f"apple_health_export/clinical-records/Observation-{i}.json", text)
    assert ops.capture_tool(chart.ctx, {"op": "import", "path": str(path)})["status"] == status


def test_a_medication_named_by_reference_is_read(chart):
    reply = chart(order("m1", "2025-01-05", name="Metformin 500 mg tablet", reference=True), order("m2", "2025-02-01", name="", reference=True))
    assert reply["counts"]["medication"] == 1 and reply["counts"]["skipped:MedicationRequest:name"] == 1
    assert chart.trend(op="compare", metric="weight", drug="metformin")["pivot"] == "2025-01-05"
    assert "Metformin 500 mg tablet start 2025-01-05 Health records" in chart.page()


def ago(days):
    return (date.today() - timedelta(days=days)).isoformat()


def test_renewals_are_one_course_from_its_first_day(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), "completed"), order("m2", ago(110), "completed"), order("m3", ago(20)))
    reply = chart.trend(op="compare", metric="weight", drug="semaglutide")
    assert reply["pivot"] == ago(200)
    assert reply["other_starts"] == [{"date": ago(110), "renewal": True}, {"date": ago(20), "renewal": True}]
    page = chart.page()
    assert f"Ozempic 0.5 mg/dose pen start; prescribed again 2 times, last on {ago(20)} {ago(200)} Health records" in page
    assert f"before Ozempic started ({ago(200)})" in page and "no longer taken" not in page


def test_a_new_strength_is_named_and_a_stop_ends_the_course(chart):
    weigh(chart, *map(ago, range(1, 60)))
    chart(order("m1", ago(200), "completed", "Ozempic 0.25 mg/dose pen"), order("m2", ago(170)))
    assert chart.trend(op="compare", metric="weight", drug="semaglutide")["pivot"] == ago(200)
    assert (f"Ozempic 0.25 mg/dose pen start; prescribed again 1 time, last on {ago(170)} as Ozempic 0.5 mg/dose pen {ago(200)}"
            in chart.page())
    for event, day in (("stop", ago(150)), ("start", ago(40))):
        ops.capture_tool(chart.ctx, {"op": "medication", "drug": "semaglutide", "event": event, "date": day, "confirm": True})
    chart(order("m3", ago(30), "completed"))
    reply = chart.trend(op="compare", metric="weight", drug="semaglutide")
    assert reply["pivot"] == ago(40)
    assert [(s["date"], s["renewal"]) for s in reply["other_starts"]] == [(ago(200), False), (ago(170), True), (ago(30), True)]
    page = chart.page()
    assert f"before Semaglutide started ({ago(40)})" in page
    assert f"Semaglutide start; prescribed again 1 time, last on {ago(30)} as Ozempic 0.5 mg/dose pen {ago(40)} You" in page


def test_a_hidden_start_is_counted_and_never_listed(chart):
    ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": "start", "date": "2025-01-05",
                                 "text": "during the pregnancy", "confirm": True})
    chart(order("m1", "2025-02-05", name="Warfarin 5 mg"))
    chart.ctx.config["hidden_categories"] = ["reproductive"]
    reply = chart.trend(op="compare", metric="weight", drug="warfarin")
    assert (reply["pivot"], reply["withheld"]) == ("2025-02-05", 1) and "2025-01-05" not in json.dumps(reply)
