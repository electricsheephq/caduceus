"""A lab value, range or medication in an answer or the brief is what the record says, or the answer says what differs."""
import html
import json
import re
import time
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
    (0.004, "0.004"), (0.068, "0.068"), (2.345, "2.345"), (0.00001, "0.00001"), (168.0, "168"), (12345.5, "12,345.5"), (0, "0"),
    (7.999999999999999, "8"), (7.3999999999999995, "7.4"), (1234567890123, "1,234,567,890,123"), (100, "100"), (1200, "1,200")])
def test_the_brief_prints_a_result_and_its_range_as_recorded(chart, value, printed):
    chart(lab(value, TSH, unit="mIU/L", name="TSH", referenceRange=[{"low": {"value": 0.004}, "high": {"value": 4.125}}]))
    assert f"2025-01-02 {printed} mIU/L 0.004 to 4.125" in chart.page(specialty="endocrinology")
    assert chart.values("TSH") == [value]


def test_a_converted_result_is_rounded_and_says_so(chart):
    chart(lab(53, A1C, unit="mmol/mol", name="Hemoglobin A1c"))
    page = chart.page()
    assert "2025-01-02 7 % " in page and "Results converted: 1 from mmol/mol." in page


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
    assert "Not in the chart: 2 recorded with a sign or in words." in page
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


@pytest.mark.parametrize(("when", "first"), [("2025-01-12", "final"), ("2025-01-02", "preliminary")])
def test_a_bare_id_used_by_two_hospitals_keeps_both_results(chart, when, first):
    chart(lab(99, when="2025-01-02", status=first, subject={"reference": "Patient/a"}, **OLD))
    chart(lab(120, when=when, status="corrected" if first == "final" else "final", subject={"reference": "Patient/b"}, **NEW))
    assert chart.values("glucose") == [99, 120]


def test_a_hidden_copy_does_not_take_the_place_of_a_visible_one(chart):
    chart(lab(99, when="2025-01-02T05:00:00-05:00", note=[{"text": "pregnancy"}]), base=A)
    chart(lab(99, when="2025-01-02T10:00:00Z"), base=B)
    chart.ctx.config["hidden_categories"] = ["reproductive"]
    reply = chart.ask("glucose")
    assert [(p["value"], p["date"]) for p in reply["points"]] == [(99, "2025-01-02T10:00:00Z")]
    assert reply["withheld"] == 1 and "pregnancy" not in json.dumps(reply)
    assert ops.trend_tool(chart.ctx, {"op": "metrics"})["clinical_series"][0]["count"] == 1
    assert "2025-01-02 10:00 UTC 99 mg/dL" in chart.page()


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


def test_a_new_strength_has_its_own_row_and_a_stop_ends_the_course(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), "completed", "Ozempic 0.25 mg/dose pen"), order("m2", ago(170)))
    assert chart.trend(op="compare", metric="weight", drug="semaglutide")["pivot"] == ago(200)
    page = chart.page()
    assert f"Ozempic 0.25 mg/dose pen start (no longer taken; stop date unknown) {ago(200)}" in page
    assert f"Ozempic 0.5 mg/dose pen start {ago(170)}" in page and f"before Ozempic started ({ago(200)})" in page
    for event, day in (("stop", ago(150)), ("start", ago(40))):
        ops.capture_tool(chart.ctx, {"op": "medication", "drug": "semaglutide", "event": event, "date": day, "confirm": True})
    chart(order("m3", ago(30), "completed"))
    reply = chart.trend(op="compare", metric="weight", drug="semaglutide")
    assert reply["pivot"] == ago(40)
    assert [(s["date"], s["renewal"]) for s in reply["other_starts"]] == [(ago(200), False), (ago(170), True), (ago(30), True)]
    page = chart.page()
    assert f"before Ozempic started ({ago(40)})" in page
    assert f"Semaglutide start {ago(40)} You" in page
    assert f"Ozempic 0.5 mg/dose pen start (no longer taken; stop date unknown) {ago(30)}" in page


def allergy(name):
    return {"resourceType": "AllergyIntolerance", "id": "a1", "code": {"text": name}, "category": ["medication"],
            "clinicalStatus": {"coding": [{"code": "active"}]}}


def test_a_combination_is_never_a_renewal_of_one_of_its_drugs(chart):
    plain, both = "Hydrochlorothiazide 25 mg oral tablet", "Hydrochlorothiazide 12.5 mg / lisinopril 10 mg oral tablet"
    chart(order("m1", ago(200), "completed", plain), order("m2", ago(100), name=both), order("m3", ago(20), "completed", plain),
          allergy("Lisinopril"))
    page = chart.page()
    assert f"{both} start {ago(100)}" in page and "On both lists" in page
    assert f"{plain} start; prescribed again 1 time, last on {ago(20)} (no longer taken" in page


@pytest.mark.parametrize("names", [("Vitamin b 12 1000 mcg", "Vitamin b 6 50 mg"), ("Insulin 70/30", "Insulin 100 unit/ml lispro")])
def test_two_medicines_with_a_common_first_word_keep_their_rows(chart, names):
    chart(order("m1", ago(200), name=names[0]), order("m2", ago(100), name=names[1]))
    page = chart.page()
    assert all(f"{name} start {day}" in page for name, day in zip(names, (ago(200), ago(100)))) and "prescribed again" not in page


def test_one_strength_that_ended_says_nothing_about_the_other(chart):
    chart(order("m1", ago(200), name="Warfarin sodium 5 mg"), order("m2", ago(100), "completed", "Warfarin sodium 1 mg"),
          allergy("Warfarin"))
    page = chart.page()
    assert f"Warfarin sodium 5 mg start {ago(200)}" in page and "On both lists" in page
    assert f"Warfarin sodium 1 mg start (no longer taken; stop date unknown) {ago(100)}" in page


def statement(rid, name, start, end=None, status="active"):
    return {"resourceType": "MedicationStatement", "id": rid, "status": status, "medicationCodeableConcept": {"text": name},
            "effectivePeriod": {"start": start, **({"end": end} if end else {})}}


def test_a_change_of_strength_on_one_day_keeps_the_course_and_the_drug(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(statement("m1", "Lisinopril 10 mg", ago(200), ago(90), "stopped"), order("m2", ago(90), name="Lisinopril 20 mg"),
          allergy("Lisinopril"))
    reply = chart.trend(op="compare", metric="weight", drug="lisinopril")
    assert (reply["pivot"], reply["other_starts"]) == (ago(200), [{"date": ago(90), "renewal": True}])
    page = chart.page()
    assert "On both lists" in page and f"before Lisinopril started ({ago(200)})" in page


def test_a_record_that_says_stopped_is_shown_beside_the_users_own_start(chart):
    ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": "start", "date": ago(200), "confirm": True})
    chart(order("m1", ago(50), "stopped", "Warfarin"))
    page = chart.page()
    assert f"Warfarin start {ago(200)} You" in page
    assert f"Warfarin start (no longer taken; stop date unknown) {ago(50)} Health records" in page


@pytest.mark.parametrize(("names", "first"), [
    (("Метформин 500 mg", "Метформин 850 mg"), 0), (("Paracétamol 500 mg", "Paracétamol 1 g"), 0),
    (("Warfarin sodium 5 mg", "Warfarin sodium 1 mg"), 0), (("Levothyroxine 50 mcg", "Levothyroxine sodium 75 mcg"), 0),
    (("Lisinopril 10 mg tablet", "Lisinopril oral tablet 20 mg"), 0), (("24 HR Tolterodine 2 mg", "Tolterodine 4 mg"), 0), (("Vitamin D3 1000 unit", "Vitamin B 12 500 mcg"), 1),
    (("Insulin glargine 100 unit/ml", "Insulin lispro 100 unit/ml"), 1), (("Vitamin B 6 50 mg", "Vitamin B 12 500 mcg"), 1)])
def test_the_comparison_in_the_brief_starts_with_that_medicine(chart, names, first):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), name=names[0]), order("m2", ago(100), name=names[1]))
    assert f" started ({ago((200, 100)[first])})" in chart.page()


def test_the_chart_marks_each_course_once_and_its_labels_never_overlap(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), "completed", "Ozempic 0.25 mg/dose pen"), order("m2", ago(170)), order("m3", ago(160), name="Warfarin 5 mg"),
          order("m4", ago(150), name="Metformin 500 mg"), order("m5", ago(140), name="Metformin 500 mg / sitagliptin 50 mg"))
    chart_of_weight = chart.page(raw=True).partition("<title>Weight")[2].partition("</svg>")[0]
    assert chart_of_weight.count("stroke-dasharray") == 4  # the second Ozempic strength is no new start
    labels = [(float(x), int(y), text) for x, y, text in re.findall(r'<text x="([\d.]+)" y="(222|236)"[^>]*>([^<]*)</text>', chart_of_weight)]
    assert [text for *_, text in labels][:2] == ["Ozempic start", "Warfarin start"]
    for x, y, text in labels:
        assert not any(y == row and x < at < x + 7 * len(text) for at, row, _ in labels)


@pytest.mark.parametrize(("second", "label"), [
    ("Metformin 500 mg/sitagliptin 50 mg", "Metformin / Sitagliptin start"), ("Metformin 500 mg/Sitagliptin phosphate 50 mg", "Metformin / Sitagliptin start"),
    ("Metformin 500 mg/penicillamine 250 mg", "Metformin / Penicillamine start"),
    ("Metformin 850 mg/tablet", None), ("METFORMIN 250MCG/SALMETEROL 50MCG/BLSTR INHL DISK 60", "Metformin / Salmeterol start"), ("Metformin 100 mg/ml oral solution 5 ml", None), ("Metformin 850 mg/dose pack 30 tablets", None)])
def test_a_combination_written_without_spaces_gets_its_own_mark(chart, second, label):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(150), name="Metformin 500 mg"), order("m2", ago(60), name=second))
    found = re.findall(r">([^<>]*) start<", chart.page(raw=True).partition("<title>Weight")[2].partition("</svg>")[0])
    assert ([f"{name} start" for name in found if "/" in name] or [None])[0] == label and "Metformin" in found


def marks(chart):
    """The labels in the weight chart of the brief, without "start"."""
    return re.findall(r">([^<>]*) start<", chart.page(raw=True).partition("<title>Weight")[2].partition("</svg>")[0])


@pytest.mark.parametrize("names", [
    ("Sacubitril/valsartan 24 mg/26 mg", "Sacubitril/valsartan 49 mg/51 mg", "Sacubitril/valsartan 97 mg/103 mg"),
    ("Losartan/hydrochlorothiazide 50 mg-12.5 mg", "Losartan/hydrochlorothiazide 100 mg-12.5 mg", "Losartan/hydrochlorothiazide 100 mg-25 mg"),
    ("Metformin 500 mg / sitagliptin 50 mg", "Metformin 1000 mg/sitagliptin 50 mg", "Metformin 1,000 mg / Sitagliptin 100 mg"),
    ("Fluticasone 44 mcg/actuat inhaler 120", "Fluticasone 110 mcg/actuat inhaler 120", "Fluticasone 220 mcg/actuation"),
    ("Fluticasone 44 mcg/aerosol inhaler 120", "Fluticasone 110 mcg/aerosol inhaler 120"),
    ("Mupirocin 20 mg/gram ointment", "Mupirocin 20 mg/gram ointment 22 g"), ("Colestipol 5 mg/scoop 500 g", "Colestipol 7 mg/scoop 500 g"),
    ("Albuterol 90 mcg/aerosol inhaler 8.5 g", "Albuterol 108 mcg/aerosol inhaler 8.5 g"),
    ("Insulin glargine 100 units/milliliter 10 ml", "Insulin glargine 300 units/milliliter 3 ml", "Insulin glargine 100 unit/ml 300 unit pen"),
    ("Testosterone 1.62 mg/pump 88 g", "Testosterone 20.25 mg/pump 75 g", "Testosterone 1 mg/gram 5 g")])
def test_another_strength_is_no_new_start(chart, names):
    weigh(chart, *map(ago, range(1, 230)))
    chart(*(order(f"m{i}", ago(day), name=name) for i, (day, name) in enumerate(zip((200, 130, 60), names))))
    assert marks(chart) == ["Metformin / Sitagliptin" if "sitagliptin" in names[0] else names[0].split()[0]]


def test_a_very_long_name_takes_no_time():
    from caduceus.brief import _COMBINED
    began = time.monotonic()
    _COMBINED.sub("", "Metformin " + "5" * 50_000)
    assert time.monotonic() - began < 2


def test_a_combination_stopped_without_its_strength_and_written_again_starts_twice(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), name="Losartan/hydrochlorothiazide 50 mg-12.5 mg"))
    ops.capture_tool(chart.ctx, {"op": "medication", "drug": "losartan/hydrochlorothiazide", "event": "stop", "date": ago(150), "confirm": True})
    chart(order("m2", ago(60), name="Losartan/hydrochlorothiazide 50 mg-12.5 mg"))
    assert len(marks(chart)) == 2


def test_the_chart_names_both_medicines_of_a_combination_inside_its_edges(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(50), name="Hydrochlorothiazide 12.5 mg / lisinopril 10 mg"))
    assert re.search(r'text-anchor="end"[^>]*>Hydrochlorothiazide / Lisinopril start<', chart.page(raw=True))


def test_a_prescription_written_the_day_the_last_one_ended_continues_the_course(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(statement("s1", "Lisinopril 10 mg", ago(200), ago(90), "completed"), order("m2", ago(90), name="Lisinopril 10 mg"),
          order("m3", ago(30), name="Lisinopril 10 mg"))
    assert chart.trend(op="compare", metric="weight", drug="lisinopril")["pivot"] == ago(200)


def test_the_comparison_names_the_whole_medicine(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(200), name="Insulin glargine 100 unit/ml"), order("m2", ago(100), name="24 HR Insulin lispro 100 unit/ml"))
    assert f"before Insulin lispro started ({ago(100)})" in chart.page()


@pytest.mark.parametrize("same_day", [
    (statement("s1", "Lisinopril 10 mg", ago(200), ago(150), "completed"), order("m1", ago(150), "stopped", "Lisinopril 10 mg")),
    (statement("s1", "Lisinopril 10 mg", ago(150), ago(150), "completed"),)], ids=["next-one-stopped", "one-day"])
def test_a_course_that_ended_does_not_run_on(chart, same_day):
    weigh(chart, *map(ago, range(1, 230)))
    chart(*same_day)
    chart(order("m2", ago(50), name="Lisinopril 10 mg"))
    assert chart.trend(op="compare", metric="weight", drug="lisinopril")["pivot"] == ago(50)


def test_a_later_stopped_prescription_ends_a_drug_whose_dose_the_user_changed(chart):
    chart(order("m1", ago(200), name="Warfarin"), allergy("Warfarin"))
    ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": "dose_change", "date": ago(100), "dose": "2 mg", "confirm": True})
    assert "On both lists" in chart.page()
    chart(order("m2", ago(50), "stopped", "Warfarin"))
    assert "On both lists" not in chart.page()


@pytest.mark.parametrize(("days", "status", "pivot"), [
    ((560, 60), "completed", 60), ((420, 60), "completed", 420), ((560, 60), "active", 560), ((560, 300, 60), "completed", 560)])
def test_two_short_cures_over_a_year_apart_are_two_courses(chart, days, status, pivot):
    weigh(chart, *map(ago, range(1, 600)))
    chart(*[order(f"m{i}", ago(day), status, f"Amoxicillin {250 * (i + 1)} mg") for i, day in enumerate(days)])
    assert chart.trend(op="compare", metric="weight", drug="amoxicillin")["pivot"] == ago(pivot)
    if pivot == 60:
        assert "Amoxicillin start" in chart.page(raw=True)


@pytest.mark.parametrize("before", [
    (statement("s1", "Warfarin 5 mg", ago(1200), ago(60), "completed"),),
    (order("m1", ago(770), name="Warfarin 5 mg"), order("m2", ago(500), "completed", "Warfarin 1 mg")),
    (order("m1", ago(500), "completed", "warfarin"),)], ids=["long-statement", "another-strength-runs", "the-users-own-start"])
def test_a_drug_taken_without_a_break_keeps_its_first_day(chart, before):
    weigh(chart, *map(ago, range(1, 230)))
    first = {1: ago(1200), 2: ago(770)}[len(before)]
    if before[0]["resourceType"] == "MedicationRequest" and len(before) == 1:
        ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": "start", "date": first, "confirm": True})
    chart(*before, order("m9", ago(60), name="Warfarin 2 mg"))
    assert chart.trend(op="compare", metric="weight", drug="warfarin")["pivot"] == first


def test_a_stop_and_a_restart_the_user_records_on_one_day_begin_a_new_course(chart):
    weigh(chart, *map(ago, range(1, 230)))
    for event, day in (("start", ago(200)), ("stop", ago(120)), ("start", ago(120))):
        ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": event, "date": day, "confirm": True})
    chart(order("m1", ago(40), name="Warfarin 5 mg"))
    reply = chart.trend(op="compare", metric="weight", drug="warfarin")
    assert (reply["pivot"], reply["other_starts"]) == (ago(120), [{"date": ago(200), "renewal": False}, {"date": ago(40), "renewal": True}])
    assert f"before Warfarin started ({ago(120)})" in chart.page()


def test_a_prescription_after_a_stopped_one_begins_a_new_course(chart):
    weigh(chart, *map(ago, range(1, 230)))
    chart(order("m1", ago(900), "stopped"), order("m2", ago(100)))
    reply = chart.trend(op="compare", metric="weight", drug="semaglutide")
    assert (reply["pivot"], reply["other_starts"]) == (ago(100), [{"date": ago(900), "renewal": False}])
    page = chart.page()
    assert f"before Ozempic started ({ago(100)})" in page and "prescribed again" not in page
    assert f"start (no longer taken; stop date unknown) {ago(900)}" in page and f"pen start {ago(100)}" in page


# 4b. Which version is the newest

def test_a_copy_from_another_resource_never_decides_which_version_is_newer(chart):
    potassium = lambda rid, value, updated: lab(value, "2823-3", unit="mmol/L", name="Potassium", rid=rid, meta={"lastUpdated": updated},
                                                subject={"reference": "Patient/p"})
    chart(potassium("copy", 4.1, "2025-05-01T00:00:00Z"), potassium("lab", 4.1, "2025-03-06T00:00:00Z"))
    chart(potassium("lab", 6.1, "2025-03-08T00:00:00Z"))
    assert chart.values("2823-3") == [4.1, 6.1]


def test_one_number_for_two_patients_is_kept_twice(chart):
    draw = lambda when, patient: lab(99, when=when, subject={"reference": f"Patient/{patient}"})
    chart(draw("2025-01-02T05:00:00-05:00", "a"))
    chart(draw("2025-01-02T10:00:00Z", "b"))
    assert chart.values("glucose") == [99, 99]


def test_an_empty_date_in_one_result_does_not_break_the_others(chart):
    chart(lab(90, rid="o1", issued="0001-01-01T00:00:00+01:00"), lab(5, TSH, "0001-01-01T00:00:00+01:00", name="TSH", rid="o2"))
    assert chart.values("glucose") == [90]
    assert chart.trend(op="metrics")["clinical_series"]


def test_a_short_name_with_a_colon_is_not_an_address(chart):
    card = lambda value, when, issued: lab(value, when=when, rid="resource:1", issued=issued, subject={"reference": "resource:0"})
    chart(card(90, "2024-01-02", "2024-01-03T00:00:00Z"))
    chart(card(99, "2025-01-02", "2025-01-03T00:00:00Z"))
    assert chart.values("glucose") == [90, 99]


def test_a_hidden_start_is_counted_and_never_listed(chart):
    ops.capture_tool(chart.ctx, {"op": "medication", "drug": "warfarin", "event": "start", "date": "2025-01-05",
                                 "text": "during the pregnancy", "confirm": True})
    chart(order("m1", "2025-02-05", name="Warfarin 5 mg"))
    chart.ctx.config["hidden_categories"] = ["reproductive"]
    reply = chart.trend(op="compare", metric="weight", drug="warfarin")
    assert (reply["pivot"], reply["withheld"]) == ("2025-02-05", 1) and "2025-01-05" not in json.dumps(reply)


# 5. Left out is said

def test_the_brief_says_how_many_results_it_leaves_out(chart):
    chart(*[lab(100 + i, "13457-7", f"20{i + 10}-01-02", name="LDL", rid=f"o{i}") for i in range(14)],
          lab(3.1, "13457-7", "2025-01-02", "mmol/L", "LDL", "si1"), lab("<2", "13457-7", "2025-02-02", "mmol/L", "LDL", "si2"),
          lab(99, "13457-7", "2025-03-02", None, "LDL", "none"), lab(1, "13457-7", "2025-04-02", None, "LDL", "blank", valueQuantity={}))
    page = chart.page()
    assert "2023-01-02 113 mg/dL" in page and "2011-01-02" not in page
    assert "2025-03-02 99 (no unit)" in page
    assert "Results not shown: 3 older; 2 in mmol/L; 1 with no readable value." in page
    reply = chart.ask("LDL")
    assert len(reply["points"]) == 14 and reply["other_units"] == {"mmol/L": 2, "unknown": 2}


# 6. The same test under another name

def test_hba1c_without_a_code_is_named_beside_the_coded_one(chart):
    chart(lab(8, A1C, "2024-01-02", "%", "Hemoglobin A1c"), lab(6.9, None, "2025-01-02", "%", "HEMOGLOBIN A1C", "o2"),
          lab(13, "718-7", "2025-01-02", "g/dL", "Hemoglobin", "o3"))
    reply = chart.ask("HbA1c")
    assert [p["value"] for p in reply["points"]] == [8]
    assert reply["other_tests"] == [{"name": "HEMOGLOBIN A1C", "query": "HEMOGLOBIN A1C"}]
    for specialty in ("general", "endocrinology"):
        assert "Also on file, not shown here: HEMOGLOBIN A1C" in chart.page(specialty=specialty)


def test_only_an_uncoded_hba1c_answers_under_its_own_name(chart):
    chart(lab(6.9, None, "2025-01-02", "%", "Hemoglobin A1c"))
    reply = chart.ask("HbA1c")
    assert (reply["name"], reply["asked"], reply["points"][0]["value"]) == ("Hemoglobin A1c", "HbA1c", 6.9)


@pytest.mark.parametrize("category", ["laboratory", "LAB", None])
@pytest.mark.parametrize("coding", [None, {"system": "urn:oid:1.2.840.999.1", "code": "LAB454"}, {"code": "LAB454"}])
def test_a_specialty_brief_names_the_tests_it_cannot_place(chart, coding, category):
    """An HbA1c filed under the hospital's own code, or none, was missing from the endocrinology brief without a word."""
    local = lab(9.5, None, "2025-01-02", "%", "Hemoglobin A1c", category=[{"coding": [{"code": category}]}] if category else [])
    if coding:
        local["code"]["coding"] = [coding]
    chart(local, lab(99, rid="o2"))
    page = chart.page(specialty="endocrinology")
    assert "99 mg/dL" in page and "belong here: Hemoglobin A1c. Your agent" in page and "9.5" not in page
    assert chart.ask("Hemoglobin A1c")["points"][0]["value"] == 9.5  # as the line promises
    assert "belong here" not in chart.page()  # the general brief shows it


@pytest.mark.parametrize("system", ["urn:oid:2.16.840.1.113883.6.1", "LN", "http://loinc.org/", "https://loinc.org", None])
def test_a_loinc_code_is_a_standard_code_however_its_system_is_written(chart, system):
    coded, sodium = lab(9.5, A1C, "2025-01-02", "%", "Hemoglobin A1c"), lab(140, "2951-2", "2025-01-02", "mmol/L", "Sodium", "o2")
    for resource in (coded, sodium):
        resource["code"]["coding"][0]["system"] = system
    chart(coded, sodium)
    page = chart.page(specialty="endocrinology")
    assert "9.5 %" in page and "standard code" not in page


def test_a_specialty_brief_names_no_vital_sign_no_empty_panel_and_no_hidden_test(chart):
    chart(lab(61, None, "2025-01-02", "/min", "Pulse", "v", category=[{"coding": [{"code": "vital-signs"}]}]),
          lab(1, None, name="CBC panel", rid="c", valueQuantity={}), lab(5, None, name="Pregnancy test", rid="p"), lab(99, rid="o2"))
    assert "belong here: Pregnancy test. Your" in chart.page(specialty="endocrinology")
    chart.ctx.config["hidden_categories"] = ["reproductive"]
    assert "belong here" not in chart.page(specialty="endocrinology")


def test_a_long_list_of_unplaced_tests_is_in_the_order_of_names(chart):
    chart(*[lab(i, None, f"20{10 + i % 15}-01-02", name=f"test {i:02}", rid=f"o{i}") for i in range(42)],
          lab(9.5, None, "2026-01-02", "%", "Hemoglobin A1c", "new"))
    page = chart.page(specialty="endocrinology")
    assert "belong here: Hemoglobin A1c; test 00; test 01;" in page and "test 38; and 3 more. Your" in page


def test_creatinine_under_two_codes_is_named_never_merged(chart):
    chart(lab(0.9, CREATININE, "2024-01-02", name="Creatinine"), lab(1.4, "38483-4", "2025-01-02", name="Creatinine", rid="o2"))
    assert {m["query"] for m in chart.ask("creatinine")["matches"]} == {CREATININE, "38483-4"}
    assert chart.values(CREATININE) == [0.9]
    page = chart.page(specialty="nephrology")
    assert "Also on file, not shown here: Creatinine (38483-4)" in page and "1.4" not in page


def test_a_hidden_test_under_another_name_is_not_named(chart):
    chart(lab(0.9, CREATININE, name="Creatinine"), lab(1.4, "38483-4", name="Creatinine in pregnancy", rid="o2"))
    chart.ctx.config["hidden_categories"] = ["reproductive"]
    assert "pregnancy" not in json.dumps(chart.ask("creatinine")) + chart.page(specialty="nephrology")


# 7. Ranges

def limits(low, high, group=None, **extra):
    return {"low": {"value": low}, "high": {"value": high}, **({"appliesTo": [{"text": group}]} if group else {}), **extra}


@pytest.mark.parametrize(("ranges", "shown"), [
    ([limits(12, 16, "female"), limits(13.5, 18, "male")], (None, None)),
    ([limits(12, 16, age={"high": {"value": 12}}), limits(13, 17, age={"low": {"value": 12}})], (None, None)),
    ([limits(8, 20, type={"coding": [{"code": "therapeutic"}]}), limits(13, 17)], (13, 17)),
    ([limits(13, 17, type={"coding": [{"code": "normal"}]}), limits(8, 20, type={"coding": [{"code": "critical"}]})], (13, 17)),
    ([limits(12, 16, text="Female"), limits(14, 18, text="Male")], (None, None)),
    ([limits(12, 16, "female"), limits(14, 18, text="Men")], (None, None)),
    ([limits(12, 16), limits(14, 18)], (None, None)),
    ([limits(13, 17, text="13-17"), limits(13, 17)], (13, 17)),
    ([limits(13, 17)], (13, 17)),
], ids=["sex", "age", "purpose", "normal-first", "sex-as-text", "half-as-text", "unlabelled", "twice", "plain"])
def test_a_range_for_another_group_is_not_this_persons_range(chart, ranges, shown):
    chart(lab(14, "718-7", unit="g/dL", name="Hemoglobin", referenceRange=ranges))
    point = chart.ask("718-7")["points"][0]
    assert (point["reference_range"]["low"], point["reference_range"]["high"]) == shown
    assert point.get("reference_range_by_group", False) is (shown == (None, None))
    assert len(point["reference_ranges"]) == len(ranges)
    page = chart.page(specialty="oncology")
    assert ("given per group, such as sex or age" if shown == (None, None) else "13 to 17") in page
    plan = next(a for a in ops.capture_tool(chart.ctx, {"op": "session_plan"})["areas"] if a["key"] == "own_numbers")
    assert plan["items"][0]["range_flag"] == ("unknown" if shown == (None, None) else "within")


def test_a_panels_own_range_is_never_given_to_a_part_without_one(chart):
    part = {"code": {"coding": [{"system": LOINC, "code": GLUCOSE}], "text": "Glucose"}, "valueQuantity": {"value": 99, "unit": "mg/dL"}}
    panel = lab(1, "24323-8", name="Metabolic panel", referenceRange=[limits(70, 90)], component=[part])
    del panel["valueQuantity"]
    chart(panel)
    point = chart.ask("glucose")["points"][0]
    assert point["reference_range"] == {"low": None, "high": None} and point["reference_ranges"] == []
    assert "70 to 90" not in chart.page()


# 8. After a failed import

def test_a_failed_import_that_stored_samples_rebuilds_the_daily_summaries(chart):
    weigh(chart, "2026-01-01", "2026-01-02")
    weigh(chart, "2026-01-01", "2026-01-02", "2026-02-01", records=("{cut off",), name="later.zip", status="failed")
    days = [p["day"] for p in chart.trend(op="series", metric="weight", bucket="day")["points"]]
    assert days == ["2026-01-01", "2026-01-02", "2026-02-01"]


# 9. Planted bugs that no earlier test noticed

def test_oura_durations_are_in_minutes(chart, samples):
    night = {"id": "s1", "day": "2026-03-10", "type": "long_sleep", "deep_sleep_duration": 5400, "total_sleep_duration": 25200}
    samples.execute("INSERT INTO oura_document(source_id,collection,document_id,day,record_json,fetched_at) VALUES "
                    "(1,'sleep','s1','2026-03-10',?,'2026-03-11T00:00:00+00:00')", (json.dumps(night),))
    samples.commit()
    reply = chart.trend(op="series", metric="night_deep_sleep_duration", bucket="day")
    assert (reply["unit"], [p["value"] for p in reply["points"]]) == ("min", [90])


def test_a_night_across_the_clock_change_keeps_its_length(chart, samples, vault):
    from caduceus.health import eva01

    night = {"date": "2026-03-29", "asleep_min": 420, "wake_time": "2026-03-29T05:00:00Z"}  # Berlin springs forward at 02:00

    def phone(args):
        if args["kind"] == "overview":
            return {"ok": True, "devices": [{"id": "p1", "name": "Phone", "time_zone": "Europe/Berlin", "days": 1, "nights": 1, "workouts": 0}]}
        rows = {"daily": "days", "sleep": "nights", "workouts": "workouts"}[args["kind"]]
        return {"ok": True, rows: [night] if rows == "nights" else []}

    assert eva01.sync_eva01(phone, samples, vault, backfill_days=7, today=date(2026, 3, 30)).status == "succeeded"
    assert [p["value"] for p in chart.trend(op="series", metric="sleep_hours", bucket="day")["points"]] == [7]


def test_the_brief_counts_only_gaps_inside_the_data(chart):
    weigh(chart, *map(ago, range(30, 37)))
    assert f"7 days with data from {ago(36)} to {ago(30)}; 0 gaps of a week or more" in chart.page()
    weigh(chart, *map(ago, range(10, 12)), name="later.zip")
    assert "1 gap of a week or more" in chart.page()


# A replay keeps every record that states an entry

@pytest.mark.parametrize("record", [
    {"resourceType": "Condition", "code": {"text": "Asthma"}, "onsetDateTime": "2010"},
    lab(5, None, name="Invented test")], ids=["condition", "uncoded-result"])
def test_a_replay_keeps_every_record_that_states_a_diagnosis_or_result(chart, vault, record):
    from caduceus.health import replay

    table = {"Condition": "condition", "Observation": "observation"}[record["resourceType"]]
    chart({**record, "id": "a"})
    vault.execute(f"DELETE FROM {table}")  # as an earlier version that missed it left the vault
    vault.execute("DELETE FROM search_doc")
    vault.execute("DELETE FROM settings WHERE key='clinical_replay'")
    vault.execute("UPDATE import_run SET started_at='2020-01-01T00:00:00Z',finished_at='2020-01-01T00:00:01Z'")
    vault.commit()
    chart({**record, "id": "b"})
    assert replay.replay(vault)["status"] == "done"
    left = lambda: [json.loads(r[0]) for r in vault.execute(f"SELECT raw_json FROM {table}")]
    assert [d["_caduceus"]["resource_ids"] for d in left()] == [["a", "b"]]
    indexed = vault.execute("SELECT title,body FROM search_doc WHERE kind=?", (table,)).fetchall()
    assert [(r["title"], json.loads(r["body"])) for r in indexed] == [(record["code"]["text"], left()[0])]
    chart({**record, "id": "b", "status": "entered-in-error", "verificationStatus": {"coding": [{"code": "entered-in-error"}]}})
    assert [d["_caduceus"]["resource_ids"] for d in left()] == [["a"]]


def test_two_reports_never_share_a_row_so_a_replay_loses_no_id(chart, vault):
    report = {"resourceType": "DiagnosticReport", "status": "final", "code": {"text": "X-ray"}, "effectiveDateTime": "2020-01-02"}
    chart({**report, "id": "a"}, {**report, "id": "b"})
    assert vault.execute("SELECT count(*) FROM clinical_report").fetchone()[0] == 2
