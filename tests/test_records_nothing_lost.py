"""What a hospital file holds is in the answer, or the answer says that something was left out."""
import json
import sqlite3

import pytest

from caduceus import ops
from caduceus.core import paths
from caduceus.core.db import open_vault, write_txn
from caduceus.health.fhir import _key, same_unit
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
    ("valueRatio", {"numerator": {"value": 1, "comparator": "<"}, "denominator": {"value": 10}}, None, "<1:10"),
    ("valueRatio", {"numerator": {"value": 1}, "denominator": {"value": 640, "comparator": ">"}}, None, "1:>640"),
    ("valueRatio", {"numerator": {"value": 1, "code": "1"}, "denominator": {"value": 80, "unit": "1"}}, None, "1:80"),
    ("valueRatio", {"numerator": {"unit": "mg"}, "denominator": {"unit": "mL"}}, None, None), ("valueRange", {"low": {"unit": "mg"}}, None, None),
    ("valueRange", {"low": {"value": 3}, "high": {"value": 5}}, None, "3 to 5"),
    ("valueRange", {"low": {"value": 100, "unit": "/uL"}}, None, "at least 100 /uL"),
    ("valueRange", {"high": {"value": 5}}, None, "at most 5"),
    ("valueRatio", {"numerator": {"value": 1}, "denominator": {"value": 640, "comparator": "\u2265"}}, None, "1:\u2265640"),
    ("valueRatio", {"numerator": {"value": 1}, "denominator": {"value": 640, "comparator": ["<"]}}, None, None),
    ("valueRange", {"low": {"value": 3, "comparator": False}}, None, None), ("valueRange", {"low": {"value": 3, "comparator": None}}, None, "at least 3"),
    ("valueRange", {"low": {"value": 3}, "high": {"value": "n/a"}}, None, None), ("valueRange", {"low": "?", "high": {"value": 5}}, None, None),
    ("valueInteger", 7.0, 7, None),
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


# 2. Two of them at one time, corrections and withdrawals: as for any quantity

def pain(value, rid="o1", **extra):
    return sent("valueInteger", value, name="Pain score", code="72514-3", rid=rid, **extra)


def scores(chart):
    return sorted((v for v, _, _ in shown(chart.ask("72514-3"))), key=str)


def test_two_different_whole_numbers_of_one_day_are_both_kept(chart):
    for _ in range(2):  # the second export repeats both, in the other order
        chart(pain(3, "a"), pain(8, "b"))
        chart(pain(8, "b"), pain(3, "a"))
        assert scores(chart) == [3, 8]


def test_the_same_value_from_two_hospitals_is_one_result(chart):
    when = "2025-01-02T08:00:00Z"
    chart(pain(3, "a", when=when), base="https://one.example")
    chart(pain(3, "b", when=when), base="https://two.example")
    assert scores(chart) == [3]
    chart(pain(3, "a", when=when, status="entered-in-error"), base="https://one.example")
    assert scores(chart) == [3]


@pytest.mark.parametrize("again", [False, True])
def test_a_corrected_whole_number_replaces_the_first(chart, again):
    chart(pain(7))
    chart(pain(9, status="corrected"))
    if again:
        chart(pain(7), lab(90, rid="o9"))
    assert scores(chart) == [9]
    chart(pain(9, status="entered-in-error"))
    assert scores(chart) == []


def test_after_a_correction_the_replaced_copy_stays_away_and_a_new_value_is_kept(chart):
    chart(pain(3, "a"), pain(3, "b"))
    chart(pain(5, "a", status="corrected"))
    chart(pain(3, "b"), lab(90, rid="o9"))
    assert scores(chart) == [5]
    chart(pain(8, "b"))
    assert scores(chart) == [5, 8]


# 3. A vault from before 0.13.0: no value in the columns or the key, so all of one code and time shared a row

def age(*shared):
    """Turn the stored score into the row that 0.12.1 wrote, stated by the resources *shared* as well."""
    with open_vault() as vault, write_txn(vault):
        [row] = vault.execute("SELECT * FROM observation WHERE code='72514-3'").fetchall()
        document = json.loads(row["raw_json"])
        document["_caduceus"]["resource_ids"] = sorted({*document["_caduceus"]["resource_ids"], *shared} - {f"-{x}" for x in shared})
        for gone in (x[1:] for x in shared if x.startswith("-")):
            document["_caduceus"]["resource_ids"] = [x for x in document["_caduceus"]["resource_ids"] if x not in (gone, f"-{gone}")]
        key = _key(["Observation", row["code_system"], row["code"], row["effective_at"], [None, None], row["unit"], None])
        vault.execute("UPDATE observation SET value_num=NULL,value_text=NULL,dedupe_key=?,raw_json=? WHERE id=?",
                      (key, json.dumps(document, sort_keys=True, separators=(",", ":")), row["id"]))
        vault.execute("DELETE FROM settings WHERE key='migration:fhir_other_values_v1'")


def test_an_old_result_gets_its_value_without_a_new_import(chart):
    chart(pain(7, "a"))
    with open_vault() as vault:
        fresh = [tuple(row) for row in vault.execute("SELECT * FROM observation")]
    age()
    assert scores(chart) == [7]
    with open_vault() as vault:
        assert [tuple(row) for row in vault.execute("SELECT * FROM observation")] == fresh  # as if imported today
    chart(pain(7, "a"), lab(90))
    assert scores(chart) == [7]


def test_an_interrupted_fill_changes_nothing_and_runs_again(chart, monkeypatch):
    from caduceus.health import fhir

    chart(pain(7, "a"))
    age()
    fill = fhir.fill_other_values

    def killed(vault):
        fill(vault)
        raise KeyboardInterrupt

    monkeypatch.setattr(fhir, "fill_other_values", killed)
    with pytest.raises(KeyboardInterrupt), open_vault():
        pass
    with sqlite3.connect(paths.data_dir() / "vault.db") as raw:
        assert raw.execute("SELECT value_num FROM observation").fetchall() == [(None,)]
        assert not raw.execute("SELECT 1 FROM settings WHERE key='migration:fhir_other_values_v1'").fetchone()
    monkeypatch.setattr(fhir, "fill_other_values", fill)
    assert scores(chart) == [7]


@pytest.mark.parametrize("pages", [0, 1, 40])
def test_a_full_disk_never_marks_the_fill_as_done(chart, monkeypatch, pages):
    """SQLite ends the transaction by itself then; the fill must stop, not go on and save its mark without the values."""
    from caduceus.core import db

    n = 1500
    chart(pain(1, "a"))
    age()
    with open_vault() as vault, write_txn(vault):
        [row] = vault.execute("SELECT * FROM observation").fetchall()
        for i in range(n):
            document = {**json.loads(row["raw_json"]), "id": f"r{i}", "valueInteger": i, "note": [{"text": "x" * 300}]}
            document["_caduceus"] = {**document["_caduceus"], "resource_ids": [f"r{i}"]}
            vault.execute("INSERT INTO observation(code_system,code,name,effective_at,category,source,source_id,dedupe_key,raw_json) "
                          "VALUES (?,?,?,?,?,'fhir',?,?,?)", (row["code_system"], row["code"], row["name"], f"2025-01-02T08:00:00.{i:06d}Z",
                                                              row["category"], row["source_id"], f"old{i}", json.dumps(document)))
        vault.execute("DELETE FROM settings WHERE key='migration:fhir_other_values_v1'")
    connect = db.connect

    def nearly_full(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute("PRAGMA cache_size=5")
        conn.execute(f"PRAGMA max_page_count={conn.execute('PRAGMA page_count').fetchone()[0] + pages}")
        return conn

    monkeypatch.setattr(db, "connect", nearly_full)
    with pytest.raises(sqlite3.OperationalError):
        open_vault().close()
    monkeypatch.setattr(db, "connect", connect)
    with open_vault() as vault:  # there is space again
        assert vault.execute("SELECT count(*) FROM observation WHERE value_num IS NULL").fetchone()[0] == 0


def test_an_old_row_whose_record_has_no_id_does_not_show_one_value_as_the_only_one(chart):
    """Two results without an id shared the row, and only the first one's record was kept."""
    chart({k: v for k, v in pain(3).items() if k != "id"})
    age()
    assert scores(chart) == [None]
    chart(*({k: v for k, v in pain(value).items() if k != "id"} for value in (3, 8)))
    assert [v for v in scores(chart) if v is not None] == [3, 8]


def test_a_vault_from_before_names_were_kept_apart_gives_both_values_back(chart):
    """An uncoded row that two resources shared, last opened before 0.3.1, goes through both changes at once."""
    def score(value, rid):
        return {**{k: v for k, v in pain(value, rid).items() if k != "code"}, "code": {"text": "Pain"}}
    def pains():
        with open_vault() as vault:
            return sorted(r[0] for r in vault.execute("SELECT value_num FROM observation WHERE value_num IS NOT NULL"))
    chart(score(3, "a"))
    with open_vault() as vault, write_txn(vault):
        [row] = vault.execute("SELECT * FROM observation").fetchall()
        document = json.loads(row["raw_json"])
        document["_caduceus"]["resource_ids"] = ["a", "b"]
        vault.execute("UPDATE observation SET value_num=NULL,dedupe_key=?,raw_json=? WHERE id=?", (
            _key(["Observation", None, None, row["effective_at"], [None, None], row["unit"], None]), json.dumps(document), row["id"]))
        vault.execute("DELETE FROM settings WHERE key IN ('migration:fhir_uncoded_names_v1','migration:fhir_other_values_v1')")
    assert pains() == []
    chart(score(3, "a"), score(8, "b"), lab(90))
    assert [v for v in pains() if v != 90] == [3, 8]


def test_a_value_corrected_before_names_were_kept_apart_does_not_come_back(chart):
    """The correction, made before 0.3.1, remembers the copy it replaced under the key of that time."""
    def score(value, rid, **extra):
        return {**{k: v for k, v in pain(value, rid, **extra).items() if k != "code"}, "code": {"text": "Pain"}}
    chart(score(3, "a"), score(3, "b"))
    chart(score(5, "a", status="corrected"))
    with open_vault() as vault, write_txn(vault):
        [row] = vault.execute("SELECT * FROM observation").fetchall()
        document = json.loads(row["raw_json"])
        [copy] = document["_caduceus"]["superseded"]
        document["_caduceus"]["superseded"][copy] = _key(["Observation", None, None, row["effective_at"], [None, None], row["unit"], None])
        vault.execute("UPDATE observation SET raw_json=? WHERE id=?", (json.dumps(document), row["id"]))
    chart(score(3, "b"), lab(90))
    with open_vault() as vault:
        assert sorted(r[0] for r in vault.execute("SELECT value_num FROM observation")) == [5, 90]


def test_an_old_row_of_two_resources_has_no_value_until_they_are_sent_again(chart):
    """The second one's value was never compared, so whose value it is isn't known."""
    chart(pain(3, "a"))
    age("b")
    assert scores(chart) == [None]
    chart(pain(8, "b"))
    assert scores(chart) == [8, None]
    chart(pain(3, "a"), lab(90))
    assert scores(chart) == [3, 8]


def test_an_old_row_whose_own_record_was_withdrawn_does_not_show_its_value(chart):
    chart(pain(3, "a"))
    age("-a", "b")
    assert scores(chart) == [None]
    chart(pain(8, "b"))
    assert scores(chart) == [8]


def test_a_withdrawal_after_the_upgrade_takes_the_old_value_along(chart):
    chart(pain(3, "a"))
    age("b")
    chart(pain(3, "a", status="entered-in-error"))
    assert scores(chart) == [None]


@pytest.mark.parametrize(("stored", "older"), [("corrected", "final"), ("final", "preliminary")])
def test_an_older_export_does_not_bring_back_a_replaced_value_in_an_old_vault(chart, stored, older):
    chart(pain(8, "a", status=stored))
    age("b")
    chart(pain(5, "a", status=older))
    assert scores(chart) == [None]  # not 5
    chart(pain(8, "a", status=stored), lab(90))
    assert 5 not in scores(chart) and 8 in scores(chart)


def test_a_result_that_leaves_its_shared_row_is_still_found_by_the_earlier_report(chart):
    report = {"resourceType": "DiagnosticReport", "id": "r1", "status": "final", "effectiveDateTime": "2025-01-02",
              "code": {"text": "Pain chart"}, "result": [{"reference": "Observation/a"}]}
    chart(pain(3, "a"), report)
    age("b")
    chart(pain(3, "a"), lab(90))
    ref = next(r["ref"] for r in ops.search_tool(chart.ctx, {"kinds": ["report"]})["results"])
    assert 3 in [r["value_num"] for r in ops.search_tool(chart.ctx, {"ref": ref})["results"]]  # beside the row it left


@pytest.mark.parametrize("raw", ["{", "[]", "null", "7", '"x"', '{"_caduceus": 3, "valueInteger": 3}', '{"valueDateTime": "2025\\ud800"}'])
def test_one_unreadable_record_never_keeps_the_vault_closed(chart, raw):
    chart(pain(3, "a"), lab(90))
    with open_vault() as vault, write_txn(vault):
        vault.execute("UPDATE observation SET value_num=NULL,raw_json=? WHERE code='72514-3'", (raw,))
        vault.execute("DELETE FROM settings WHERE key='migration:fhir_other_values_v1'")
    for _ in range(2):
        assert [v for v, _, _ in shown(chart.ask("glucose"))] == [90]


# 4. One unit, two spellings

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
    chart(lab(5.0, unit="MMOL/L"), *(lab(90 + i, rid=f"o{i}", when=f"2025-02-0{i}", unit="MG/DL") for i in (2, 3)))
    first, *_ = chart.ask("glucose")["points"]
    assert first["unit"] == "MG/DL" and first["value"] == pytest.approx(90.08)
    assert first["converted_from"] == "MMOL/L" and "unit_normalized_from" not in first


@pytest.mark.parametrize(("one", "other", "same"), [
    ("mg/dL", "MG/DL", True), ("ug/L", "\u00b5g/L", True), ("ug/L", "\u03bcG/L", True), ("mcg/dL", "UG/DL", True), ("gm/dL", "g/dL", True),
    ("MMOL/L", "mmol/L", True), ("K/uL", "K/UL", True), ("fL", "FL", True), ("U/L", "u/l", True), ("mg / dL", "mg/dL", True),
    ("mU/L", "MU/L", False), ("mIU/mL", "MIU/ML", False), ("G/L", "g/L", False), ("M/uL", "m/uL", False),
    ("mg/dL", "ug/dL", False), ("10 3/uL", "103/uL", False), ("mg/dL", "mg/L", False), ("mmol/L", "umol/L", False), ("10*3/uL", "10*6/uL", False), ("%", "", False)])
def test_only_spellings_that_cannot_change_the_size_are_one_unit(one, other, same):
    assert (same_unit(one) == same_unit(other)) is same


# 5. Left out, and said so

ALLERGY = {"resourceType": "AllergyIntolerance", "id": "a1", "code": {"text": "Penicillin"}}
VERIFICATION = "http://terminology.hl7.org/CodeSystem/allergyintolerance-verification"


def allergy(status):
    return {**ALLERGY, "verificationStatus": {"coding": [{"system": VERIFICATION, "code": status}]}}


@pytest.mark.parametrize("status", ["refuted", "entered-in-error"])
def test_a_ruled_out_allergy_leaves_a_sentence_but_no_entry(chart, status):
    chart(allergy(status), {"resourceType": "MedicationStatement", "id": "m1", "status": "active", "effectiveDateTime": "2025-01-02",
                            "medicationCodeableConcept": {"text": "penicillin V 500 mg"}})
    answer = ops.search_tool(chart.ctx, {"kinds": ["allergy"]})
    assert answer["results"] == [] and "an allergy entry is marked as ruled out or entered in error" in answer["note"]
    assert "enicillin" not in answer["note"] and "safe" not in answer["note"]
    page = chart.page()
    assert "an allergy entry is marked as ruled out" in page and "On both lists" not in page
    assert "That doesn't mean there are none." in page
    assert "ruled out" not in ops.search_tool(chart.ctx, {"kinds": ["procedure"]})["note"]


def test_with_records_hidden_nothing_is_said_about_left_out_entries(chart):
    chart(allergy("refuted"), lab(161, "2951-2", unit="mmol/L", name="Sodium", status="entered-in-error"))
    chart.ctx.config["hidden_categories"] = ["records"]
    said = json.dumps([ops.search_tool(chart.ctx, {"kinds": ["allergy"]}), chart.ask("sodium")]) + chart.page()
    assert "imported file" not in said


def test_a_current_allergy_brings_no_such_sentence(chart):
    chart(allergy("confirmed"))
    assert "ruled out" not in json.dumps(ops.search_tool(chart.ctx, {"kinds": ["allergy"]})) + chart.page()


def test_a_withdrawn_result_is_mentioned_when_nothing_is_found(chart):
    chart(lab(161, "2951-2", unit="mmol/L", name="Sodium", status="entered-in-error"), lab(90, rid="o2"))
    assert "a result is marked as cancelled or entered in error" in chart.ask("sodium")["note"]
    assert "161" not in json.dumps(chart.ask("sodium"))
    assert "cancelled" not in json.dumps(chart.ask("glucose"))


# 6. Codes that only look standard

@pytest.mark.parametrize("code", ["2024-LAB-1", "30A1C-2"])
def test_a_local_code_that_looks_standard_is_named_in_a_specialty_brief(chart, code):
    result = lab(5, code, unit="U", name="House test")
    result["code"]["coding"][0]["system"] = "urn:clinic"
    chart(result)
    assert "On file without a standard code" in (page := chart.page(specialty="endocrinology")) and "House test" in page
