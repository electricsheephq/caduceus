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
    def add(*tests, day="2026-10-01", specimen=None):
        entries = []
        for number, (code, name, value, unit) in enumerate(tests):
            concept = {"text": name, **({"coding": [{"system": LOINC, "code": code}]} if code else {})}
            entries.append({"resource": {
                "resourceType": "Observation", "id": f"o{number}", "status": "final", "code": concept,
                "category": [{"coding": [{"code": "laboratory"}]}], "effectiveDateTime": day,
                "valueQuantity": {"value": value, "unit": unit}, **({"specimen": specimen if isinstance(specimen, dict) else {"display": specimen}} if specimen else {})}})
        path = tmp_path / "records.json"
        path.write_text(json.dumps({"resourceType": "Bundle", "type": "collection", "entry": entries}))
        assert ops.capture_tool(fake_ctx, {"op": "import", "path": str(path)})["status"] == "succeeded"

    def ask(lab, **window):
        return ops.trend_tool(fake_ctx, {"op": "labs", "lab": lab, **window})

    def page():
        return Path(ops.capture_tool(fake_ctx, {"op": "brief"})["path"]).read_text(encoding="utf-8")

    def brief():
        return {html.unescape(title): " ".join(html.unescape(re.sub("<[^>]+>", " ", body)).split())
                for title, body in re.findall(r"<div class='panel'><h3>(.*?)</h3>(.*?)</table>", page(), re.S)}

    add.ask, add.brief, add.brief_page = ask, brief, page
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


@pytest.mark.parametrize(("lab", "name"), [
    ("hemoglobin", A1C[1]), ("LDL", VLDL[1]), ("AST", "Fasting glucose"), ("vitamin B1", "Vitamin B12"), ("PT", "PTH, Intact"),
    ("protein C", "C-Reactive Protein"), ("HDL cholesterol", "Cholesterol.total/Cholesterol in HDL [Mass Ratio] in Serum"),
    ("HDL cholesterol", "Cholesterol/HDL"), ("free testosterone", "Testosterone Free/Testosterone.total"),
    ("free PSA", "% Free PSA"), ("testosterone", "Testosterone [Free]"), ("total testosterone", "Testosterone [Free]"),
    ("hemoglobin", "Average glucose from hemoglobin A1c"), ("creatinine", "Creatinine (urine)"),
    ("bilirubin", "Bilirubin, direct"), ("LDL ratio", "LDL / HDL Ratio"), ("HDL/LDL ratio", "LDL / HDL Ratio"), ("CD8:CD4 ratio", "CD4:CD8 Ratio"), ("HDL to LDL ratio", "LDL to HDL Ratio"), ("creatinine/albumin", "Albumin/Creatinine [Mass Ratio] in Urine"), ("DHEA", "DHEAS"),
    ("cholesterol/hdl", "HDL Cholesterol"), ("% free PSA", "PSA, Free"), ("testosterone free/total", "Testosterone, Free"), ("total cholesterol", "Total cholesterol/HDL ratio"), ("T4", "T4, Free")])
def test_the_only_near_match_is_named_without_its_value(records, lab, name):
    records(("9999-9", name, 99, "mg/dL"))
    reply = records.ask(lab)
    assert (reply["name"], reply["points"], reply["matches"]) == (lab, [], [{"name": name, "query": "9999-9"}])
    assert "99.0" not in json.dumps(reply) and "can be other tests" in reply["note"]


@pytest.mark.parametrize(("lab", "name"), [
    ("platelets", "Platelets [#/volume] in Blood by Automated count"), ("platelet count", "Platelets"),
    ("total cholesterol", "Cholesterol [Mass/volume] in Serum or Plasma"), ("ferritin level", "Ferritin"),
    ("blood urea nitrogen", "Urea nitrogen [Mass/volume] in Ser/Plas"), ("triglycerides", "Triglyceride [Mass/volume] in Serum"),
    ("hemoglobin A1c", "HbA1c"), ("A1c", "Hemoglobin A1c/Hemoglobin.total in Blood"), ("glycated hemoglobin A1c", "HBA1C"),
    ("hematocrit", "Hematocrit [Volume Fraction] of Blood by Automated count"), ("LDL/HDL ratio", "LDL / HDL Ratio"),
    ("% free PSA", "PSA, Free %"), ("free T4", "T4, Free"), ("ferritin", "Ferritin, serum"), ("total cholesterol", "Cholesterol, Total"),
    ("cholesterol", "Cholesterol [Mass/volume] in Serum or Plasma"), ("testosterone", "Testosterone, total")])
def test_the_same_test_written_differently_answers(records, lab, name):
    records(("9999-9", name, 99, "mg/dL"), VLDL)
    reply = records.ask(lab)
    assert (reply["name"], reply["asked"], [p["value"] for p in reply["points"]]) == (name, lab, [99])


def test_a_count_is_not_answered_with_a_share(records):
    records(("770-8", "Neutrophils", 60, "%"), ("751-8", "Neutrophils (Absolute)", 3.6, "10*3/uL"))
    reply = records.ask("neutrophil count")
    assert reply["points"] == [] and {m["query"] for m in reply["matches"]} == {"770-8", "751-8"}
    assert [p["value"] for p in records.ask("neutrophils")["points"]] == [60]


@pytest.mark.parametrize(("stored", "other"), [("DHEAS", "dhea"), ("Mucus", "mucu"), ("Hematuria, gross", "gros")])
def test_a_word_that_only_ends_in_s_is_not_a_plural(records, stored, other):
    records(("9999-9", stored, 99, "ug/dL"))
    assert [p["value"] for p in records.ask(stored)["points"]] == [99] and records.ask(other)["points"] == []


@pytest.mark.parametrize("kind", [{"text": "Urine"}, {"coding": [{"code": "UR", "display": "Urine"}]}])
def test_the_type_of_a_specimen_is_read(records, kind):
    records((None, "Glucose", 0, "mg/dL"), specimen={"type": kind})
    assert "not from blood" in records.ask("glucose")["specimen_note"]


def test_vitamin_d_asks_which_one(records):
    records(("1989-3", "25-hydroxyvitamin D3", 31, "ng/mL"), ("1649-3", "Vitamin D 1,25-dihydroxy", 45, "pg/mL"))
    reply = records.ask("vitamin d")
    assert reply["points"] == [] and {m["query"] for m in reply["matches"]} == {"1989-3", "1649-3"}


def test_two_tests_with_one_name_can_be_told_apart(records):
    records(CREAT[:1] + ("Creatinine", 0.9, "mg/dL"), day="2026-09-01")
    records(("2161-8", "Creatinine", 110, "mg/dL"))
    assert {(m["query"], m["unit"], m["last"]) for m in records.ask("creatinine")["matches"]} == {
        ("2160-0", "mg/dL", "2026-09-01"), ("2161-8", "mg/dL", "2026-10-01")}


def test_a_newer_coded_result_with_the_same_name_is_pointed_at(records):
    records((None, "Creatinine", 1.4, "mg/dL"), day="2019-01-01")
    assert "note" not in records.ask("Creatinine")
    records(("2160-0", "Creatinine", 0.9, "mg/dL"))
    reply = records.ask("Creatinine")
    assert [p["value"] for p in reply["points"]] == [1.4]
    assert "newer results, up to 2026-10-01, in mg/dL" in reply["note"] and "2160-0" in reply["note"]
    assert "another specimen" in reply["note"]
    none = records.ask("Creatinine", start="2026-01-01")["note"]
    assert "in these dates" in none and "newer results, up to 2026-10-01" in none


def test_an_older_or_differently_named_test_is_not_called_newer(records):
    records((None, "Creatinine", 1.4, "mg/dL"), ("9999-9", "Creatinine, whole blood", 0.8, "mg/dL"))
    records(("2160-0", "Creatinine", 0.9, "mg/dL"), day="2019-01-01")
    assert "note" not in records.ask("Creatinine")


@pytest.mark.parametrize("specimen", ["Blood, drawn during fasting", "Plasma, sodium fluoride", "Serum", "Infected blood",
                                      "Blood after infusion fluid"])
def test_a_blood_sample_is_not_taken_for_another_specimen(records, specimen):
    records((None, "Glucose", 95, "mg/dL"), specimen=specimen)
    records(("2345-7", "Glucose", 96, "mg/dL"), day="2026-10-02")
    reply = records.ask("glucose")
    assert [p["value"] for p in reply["points"]] == [95, 96] and "other_specimen" not in reply


def test_a_coded_urine_result_says_so(records, fake_ctx):
    records(("5792-7", "Glucose", 0, "mg/dL"), specimen="Urine")
    assert "not from blood" in records.ask("glucose")["specimen_note"] and "not from blood" in records.ask("5792-7")["specimen_note"]
    assert "not from blood" in records.brief_page()
    areas = ops.capture_tool(fake_ctx, {"op": "session_plan"})["areas"]
    assert "not from blood" in next(a for a in areas if a["key"] == "own_numbers")["items"][0]["specimen_note"]


@pytest.mark.parametrize("asked", ["neutrophil count", "neutrophil count?", "Neutrophil-count", "neutrophil counts"])
@pytest.mark.parametrize(("share", "value", "unit"), [("Neutrophils", 60, "%"), ("Neutrophils [Number Fraction] in Blood", 0.6, "1"),
                                                    ("Neutrophils", 60, "percent"), ("Neutrophils", 60, "% of WBC"), ("Neutrophils", 60, "/100 WBC"),
                                                    ("Neutrophils", 60, "/100{WBCs}"), ("Neutrophils", 60, "percentage"), ("Neutrophils", 60, "per 100 WBC"), ("Neutrophils", 60, "PCT")])
def test_a_count_is_never_answered_with_a_share(records, asked, share, value, unit):
    records((None, share, value, unit), (None, "Neutrophils (Absolute)", 4.1, "10*3/uL"))
    assert not records.ask(asked).get("points")


def test_the_inverse_ratio_is_not_taken_for_the_one_asked(records):
    records((None, "LDL / HDL Ratio", 2.5, "ratio"), (None, "HDL/LDL ratio calculated", 0.4, "ratio"))
    assert not records.ask("HDL/LDL ratio").get("points")  # the reply names both to choose from
    records((None, "HDL / LDL ratio", 0.4, "ratio"))
    for asked, value in (("HDL/LDL ratio", 0.4), ("LDL/HDL ratio", 2.5)):
        assert [p["value"] for p in records.ask(asked)["points"]] == [value]


@pytest.mark.parametrize(("code", "first", "values", "note"), [
    ("5792-7", None, [100, 250], "At least one of these results is from another specimen"), ("2345-7", None, [100], None),
    ("2160-0", "Serum", [100], None)])
def test_a_code_keeps_its_results_together_unless_it_is_used_for_blood(records, code, first, values, note):
    records((code, "Glucose", 100, "mg/dL"), day="2026-10-01", specimen=first)
    records((code, "Glucose", 250, "mg/dL"), day="2026-10-02", specimen="Urine")
    reply = records.ask(code)
    assert [p["value"] for p in reply["points"]] == values and ("other_specimen" in reply) == (note is None)
    assert note in reply["specimen_note"] if note else "specimen_note" not in reply


@pytest.mark.parametrize("coded", [True, False])
def test_a_short_date_range_does_not_let_a_urine_result_in(records, coded):
    records(("2345-7" if coded else None, "Glucose", 95, "mg/dL"), day="2026-09-01", specimen="Serum")
    records((None, "Glucose", 0, "mg/dL"), day="2026-10-02", specimen="Urine")
    reply = records.ask("glucose", start="2026-10-01")
    assert reply["points"] == [] and reply["other_specimen"]["count"] == 1 and "in these dates" in reply["note"]
    before = records.ask("glucose", end="2026-09-15")
    assert [p["value"] for p in before["points"]] == [95] and "other_specimen" not in before


@pytest.mark.parametrize("name", ["Protein, Urine", "Urine protein", "Glucose (stool)"])
@pytest.mark.parametrize("window", [{}, {"start": "2026-05-01"}])
def test_a_test_whose_name_says_urine_keeps_all_its_results(records, name, window):
    records((None, name, 30, "mg/dL"), day="2026-01-10")
    records((None, name, 45, "mg/dL"), day="2026-05-10", specimen="Urine")
    reply = records.ask(name, **window)
    assert [p["value"] for p in reply["points"]] == ([45] if window else [30, 45]) and "other_specimen" not in reply


@pytest.mark.parametrize("asked", ["2345-7", "glucose"])
def test_a_urine_result_under_a_blood_code_stays_out_whatever_its_name(records, asked):
    records(("2345-7", "Glucose", 95, "mg/dL"), specimen="Serum")
    records(("2345-7", "Glucose, Urine", 0, "mg/dL"), day="2026-10-02", specimen="Urine")
    reply = records.ask(asked)
    assert [p["value"] for p in reply["points"]] == [95] and reply["other_specimen"]["count"] == 1


@pytest.mark.parametrize("asked", ["urine albumin/creatinine ratio", "albumin/creatinine ratio urine", "Albumin/creatinine urine ratio"])
def test_a_ratio_in_urine_is_found_whatever_the_order_of_its_words(records, asked):
    records((None, "Albumin/Creatinine Ratio, Urine", 12, "mg/g"))
    assert [p["value"] for p in records.ask(asked)["points"]] == [12]
    assert not records.ask("urine creatinine/albumin ratio").get("points")


@pytest.mark.parametrize(("name", "same", "inverse"), [
    ("Osmolality urine/Osmolality serum", "osmolality urine/osmolality serum", "osmolality serum/osmolality urine"),
    ("Osmolality urine/Osmolality serum", "osmolality urine/osmolality", "osmolality/osmolality urine"),
    ("Osmolality Urine/Osmolality", "urine osmolality/osmolality ratio", "osmolality/osmolality urine"),
    ("Albumin urine/Creatinine serum", "urine albumin/serum creatinine", "serum albumin/urine creatinine")])
def test_urine_to_serum_is_not_serum_to_urine(records, name, same, inverse):
    records((None, name, 2.1, "ratio"))
    assert [p["value"] for p in records.ask(same).get("points", [])] == ([] if "ratio" in same else [2.1])
    assert not records.ask(inverse).get("points")


@pytest.mark.parametrize(("asked", "name", "value", "unit"), [
    ("coliform count", "Coliform", 12, "CFU/100 mL"), ("cell count", "Cell", 12, "/100 uL"), ("cell count", "Cell", 12, "/100 \u00b5L"), ("cell count", "Cell", 12, "/100 \u03bcL"), ("nucleated RBC count", "Nucleated RBC", 1, "/100 WBC"), ("NRBC count", "NRBC", 1, "/100{WBCs}")])
def test_a_count_per_100_that_is_no_share_answers(records, asked, name, value, unit):
    records((None, name, value, unit))
    assert [p["value"] for p in records.ask(asked)["points"]] == [value]


@pytest.mark.parametrize("specimen", ["Urine", "Feces", "Faecal sample", "24 hour urine", "Cerebrospinal fluid", "Saliva", "Semen",
                                      "Sweat", "Synovial fluid"])
def test_an_uncoded_urine_result_stays_out_of_the_blood_series(records, specimen):
    records((None, "Glucose", 0, "mg/dL"), specimen=specimen)
    alone = records.ask("glucose")
    assert [p["value"] for p in alone["points"]] == [0] and "not from blood" in alone["specimen_note"]
    assert "not from blood" in records.brief_page()
    records(("2345-7", "Glucose", 95, "mg/dL"), day="2026-10-02")
    reply = records.ask("glucose")
    assert [p["value"] for p in reply["points"]] == [95] and reply["other_specimen"]["count"] == 1
    assert "specimen_note" not in reply
    assert "1 from another specimen" in records.brief_page()


def test_a_test_that_was_never_on_file_is_not_blamed_on_the_dates(records):
    records(CREAT)
    for asked in ("ferritin", "2276-4"):
        assert "in these dates" not in records.ask(asked, start="2026-01-01")["note"]
        assert "op=metrics lists the names on file" in records.ask(asked)["note"]
    assert "in these dates" in records.ask("creatinine", start="2026-11-01")["note"]


def test_several_matches_are_listed_without_numbers_and_each_query_works(records):
    records(A1C, HGB, ("20570-8", "Hemoglobin, blood", 13.6, "g/dL"))
    reply = records.ask("hemoglobin")
    assert reply["points"] == [] and "Several tests" in reply["note"]
    assert {m["name"] for m in reply["matches"]} == {HGB[1], "Hemoglobin, blood"}
    assert sorted(records.ask(m["query"])["points"][0]["value"] for m in reply["matches"]) == [13.5, 13.6]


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


SHARE = ("736-9", "Lymphocytes/100 leukocytes in Blood", 31, "%")


@pytest.mark.parametrize(("lab", "stored"), [("lymphocyte", [SHARE, ("731-0", "Lymphocytes Abs", 2.1, "10*3/uL")]),
                                             ("LDL", [NIH_LDL, RATIO])])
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
    assert [m["name"] for m in records.ask(lab)["matches"]] == [name]


def test_a_closer_word_does_not_hide_a_part_of_a_word(records):
    records(("4548-4", "HbA1c (NGSP)", 6.1, "%"), ("27353-2", "Average glucose from A1c", 128, "mg/dL"))
    assert {t["name"] for t in records.ask("A1c")["matches"]} == {"HbA1c (NGSP)", "Average glucose from A1c"}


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
    assert [p["value"] for p in records.ask("glucose poc")["points"]] == [101, 102]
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
    assert reply["points"] == [] and [m["name"] for m in reply["matches"]] == ["Protein in Urine"]
    assert "withheld" not in reply


def test_hidden_tests_are_counted_not_named(records, fake_ctx):
    fake_ctx.config["privacy_level"] = "standard"
    records(("2106-3", "Choriogonadotropin (pregnancy test) in Urine", 1, "mIU/mL"), ("9999-1", "Protein in Urine", 5, "mg/dL"))
    reply = records.ask("urine")
    assert "pregnancy" not in json.dumps(reply) and reply["withheld"] == 1
