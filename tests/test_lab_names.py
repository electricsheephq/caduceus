"""A typed lab name never answers with another test under that name."""
import html
import json
import re
from pathlib import Path

import pytest

from caduceus import ops

LOINC = "http://loinc.org"
A1C = ("4548-4", "Hemoglobin A1c/Hemoglobin.total in Blood", 8.0, "%")
HGB = ("718-7", "Hemoglobin [Mass/volume] in Blood", 13.5, "g/dL")
VLDL = ("13458-5", "Cholesterol in VLDL", 22, "mg/dL")
LDL = ("13457-7", "Cholesterol in LDL [Mass/volume] in Serum", 101, "mg/dL")
CREAT = ("2160-0", "Creatinine [Mass/volume] in Serum", 0.9, "mg/dL")
URINE = ("5792-7", "Glucose [Mass/volume] in Urine", 0, "mg/dL")
AVERAGE = ("27353-2", "Estimated average glucose", 183, "mg/dL")


@pytest.fixture
def records(fake_ctx, tmp_path):
    def add(*tests, day="2026-10-01"):
        entries = []
        for number, (code, name, value, unit) in enumerate(tests):
            concept = {"text": name, **({"coding": [{"system": LOINC, "code": code}]} if code else {})}
            entries.append({"resource": {
                "resourceType": "Observation", "id": f"o{number}", "status": "final", "code": concept,
                "category": [{"coding": [{"code": "laboratory"}]}], "effectiveDateTime": day,
                "valueQuantity": {"value": value, "unit": unit}}})
        path = tmp_path / "records.json"
        path.write_text(json.dumps({"resourceType": "Bundle", "type": "collection", "entry": entries}))
        assert ops.capture_tool(fake_ctx, {"op": "import", "path": str(path)})["status"] == "succeeded"

    def ask(lab, **window):
        return ops.trend_tool(fake_ctx, {"op": "labs", "lab": lab, **window})

    def brief():
        page = Path(ops.capture_tool(fake_ctx, {"op": "brief"})["path"]).read_text(encoding="utf-8")
        return {html.unescape(title): " ".join(html.unescape(re.sub("<[^>]+>", " ", body)).split())
                for title, body in re.findall(r"<div class='panel'><h3>(.*?)</h3>(.*?)</table>", page, re.S)}

    add.ask, add.brief = ask, brief
    return add


@pytest.mark.parametrize(("lab", "stored", "name", "value"), [
    ("LDL", [LDL, VLDL], "LDL", 101),                       # a known short name finds its own code
    ("HbA1c", [A1C, HGB], "HbA1c", 8.0),
    ("718-7", [A1C, HGB], "718-7", 13.5),                   # a code
    ("creatinine", [CREAT, HGB], CREAT[1], 0.9),            # one match answers, under its own name
    ("A1c", [A1C, HGB], A1C[1], 8.0),
    ("Hemoglobin", [("718-7", "Hemoglobin", 13.5, "g/dL"), A1C], "Hemoglobin", 13.5),   # the same name wins
    ("Hemoglobin", [(None, "Hemoglobin", 13.5, "g/dL"), A1C], "Hemoglobin", 13.5),
])
def test_a_name_answers_with_its_own_test(records, lab, stored, name, value):
    records(*stored)
    reply = records.ask(lab)
    assert (reply["name"], [p["value"] for p in reply["points"]]) == (name, [value])
    assert reply.get("asked") == (None if name == lab else lab)


@pytest.mark.parametrize(("lab", "stored"), [("hemoglobin", A1C), ("LDL", VLDL)])
def test_the_only_near_match_keeps_its_own_name(records, lab, stored):
    records(stored)
    reply = records.ask(lab)
    assert (reply["name"], reply["asked"]) == (stored[1], lab)


def test_several_matches_are_listed_without_numbers_and_each_query_works(records):
    records(A1C, HGB)
    reply = records.ask("hemoglobin")
    assert reply["points"] == [] and "Several tests" in reply["note"]
    assert {m["name"] for m in reply["matches"]} == {A1C[1], HGB[1]}
    assert sorted(records.ask(m["query"])["points"][0]["value"] for m in reply["matches"]) == [8.0, 13.5]


def test_an_answer_names_the_other_tests_with_that_word(records):
    records((None, "Creatinine", 1.4, "mg/dL"), CREAT)
    reply = records.ask("Creatinine")
    assert [p["value"] for p in reply["points"]] == [1.4]
    assert [(t["name"], t["query"]) for t in reply["other_tests"]] == [(CREAT[1], "2160-0")]


def test_a_local_test_with_the_same_code_is_still_named(records, monkeypatch):
    records(LDL)
    monkeypatch.setattr("test_lab_names.LOINC", "urn:synthetic:hospital")
    records((LDL[0], "LDL cholesterol", 88, "mg/dL"))
    reply = records.ask("LDL")
    assert [p["value"] for p in reply["points"]] == [101]
    assert [t["query"] for t in reply["other_tests"]] == ["urn:synthetic:hospital|13457-7"]


def test_an_empty_date_range_does_not_turn_into_another_test(records):
    records(LDL, VLDL)
    reply = records.ask("LDL", start="2026-11-01")
    assert reply["points"] == [] and "matches" not in reply and "asked" not in reply


def test_the_brief_gives_every_test_its_own_title(records):
    records(A1C, VLDL, URINE, AVERAGE)
    panels = records.brief()
    assert set(panels) == {"HbA1c", VLDL[1], URINE[1], AVERAGE[1]}
    assert "22 mg/dL" in panels[VLDL[1]] and "183 mg/dL" in panels[AVERAGE[1]]


PLT = ("777-3", "Platelets [#/volume] in Blood by Automated count", 250, "10*3/uL")
VOLUME = ("32623-1", "Platelet mean volume [Entitic volume] in Blood", 9.8, "fL")
NIH_LDL = ("96259-7", "LDLc SerPl Calc-mCnc", 88, "mg/dL")
RATIO = ("11054-4", "LDL/HDL Ratio", 1.9, "ratio")


@pytest.mark.parametrize(("lab", "stored"), [("platelet", [PLT, VOLUME]), ("LDL", [NIH_LDL, RATIO])])
def test_a_plural_or_longer_word_is_listed_too(records, lab, stored):
    records(*stored)
    assert {m["name"] for m in records.ask(lab)["matches"]} == {test[1] for test in stored}


@pytest.mark.parametrize(("lab", "stored"), [
    ("hepatitis c", "Hepatitis B virus surface Ag in Serum"), ("protein s", "Protein in Serum"),
    ("troponin i", "Troponin T cardiac"), ("vitamin d", "Vitamin B12 and Folate")])
def test_a_single_letter_must_be_a_word_of_its_own(records, lab, stored):
    records(("1111-1", stored, 5, "ng/mL"))
    reply = records.ask(lab)
    assert reply["points"] == [] and "No results" in reply["note"]


@pytest.mark.parametrize(("lab", "name"), [
    ("vitamin d", "25-hydroxyvitamin D3+25-hydroxyvitamin D2"), ("vitamin d", "VITAMIN D3, 25-OH"),
    ("vitamin b", "VITAMIN B12"), ("vitamin k", "Vitamin K1"), ("hepatitis c", "Hepatitis C virus Ab")])
def test_a_letter_with_a_number_counts_as_that_letter(records, lab, name):
    records(("3333-3", name, 5, "ng/mL"))
    assert records.ask(lab)["name"] == name


def test_a_closer_word_does_not_hide_a_part_of_a_word(records):
    records(("4548-4", "HbA1c (NGSP)", 6.1, "%"), ("27353-2", "Average glucose from A1c", 128, "mg/dL"))
    assert [t["name"] for t in records.ask("A1c")["other_tests"]] == ["HbA1c (NGSP)"]


def test_the_brief_names_a_visible_test_beside_a_hidden_one(records, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    records(("2345-7", "Glucose, pregnancy screen", 90, "mg/dL"), (None, "Glucose meter", 101, "mg/dL"))
    page = Path(ops.capture_tool(fake_ctx, {"op": "brief"})["path"]).read_text(encoding="utf-8")
    assert "Also on file, not shown here: Glucose meter" in page and "pregnancy" not in page


@pytest.mark.parametrize("name", ["Ácido úrico", "Östradiol", "Eiweiß im Urin", "Гемоглобин"])
def test_names_with_other_letters_are_found_in_any_case(records, name):
    records(("2222-2", name, 5, "mg/dL"))
    assert [records.ask(asked)["name"] for asked in (name, name.lower())] == [name, name]


def test_one_uncoded_test_in_two_spellings_is_one_panel(records):
    records((None, "Glucose, POC", 101, "mg/dL"), (None, "GLUCOSE, POC", 102, "mg/dL"))
    assert [p["value"] for p in records.ask("glucose")["points"]] == [101, 102]
    assert len(records.brief()) == 1


def test_the_brief_names_other_tests_it_does_not_show(records, fake_ctx):
    records(LDL, NIH_LDL)
    page = Path(ops.capture_tool(fake_ctx, {"op": "brief"})["path"]).read_text(encoding="utf-8")
    assert "Also on file, not shown here: LDLc SerPl Calc-mCnc" in page


def test_only_hidden_results_in_the_window_are_counted(records, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    records(("2106-3", "Choriogonadotropin (pregnancy test) in Urine", 1, "mIU/mL"), day="2010-01-01")
    records(("9999-1", "Protein in Urine", 5, "mg/dL"), day="2020-01-01")
    reply = records.ask("urine", start="2026-01-01")
    assert (reply["name"], reply["note"]) == ("Protein in Urine", "No results for this lab in these dates.")
    assert "withheld" not in reply


def test_hidden_tests_are_counted_not_named(records, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    records(("2106-3", "Choriogonadotropin (pregnancy test) in Urine", 1, "mIU/mL"), ("9999-1", "Protein in Urine", 5, "mg/dL"))
    reply = records.ask("urine")
    assert "pregnancy" not in json.dumps(reply) and reply["withheld"] == 1
