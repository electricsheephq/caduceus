"""A result that a hospital withdrew stays gone when an older file is imported later. All data is invented."""
import json

import pytest

from caduceus import ops
from caduceus.core.db import open_vault, write_txn
from caduceus.health.fhir import _key
from tests.test_records_truth import chart, lab  # noqa: F401  (chart is a fixture)

GONE = {"status": "entered-in-error"}


def values(chart):
    answer = chart.ask("glucose")
    return sorted(p["value"] for p in answer["points"])


def dated(result, day):
    return {**result, "meta": {"lastUpdated": f"2025-02-{day:02d}T08:00:00Z"}}


@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_an_older_file_does_not_bring_a_withdrawn_result_back(chart, base):
    chart(lab(250), base=base)
    chart(lab(250, **GONE), base=base)
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"), base=base)
    assert values(chart) == [90]


@pytest.mark.parametrize("named", [False, True])
def test_a_withdrawn_titer_does_not_come_back_from_a_row_that_two_records_shared(chart, named):
    """Until 0.13.0 such a row had no value, so the withdrawal that names none has to take it from the record."""
    def titer(rid, **extra):
        result = {**lab(1, "5048-4", name="ANA titer", rid=rid, when="2025-01-02", **extra),
                  "valueRatio": {"numerator": {"value": 1}, "denominator": {"value": 640}}}
        del result["valueQuantity"]
        if extra and not named:
            del result["valueRatio"]
        return result
    chart(titer("a"))
    with open_vault() as vault, write_txn(vault):
        [row] = vault.execute("SELECT * FROM observation").fetchall()
        document = json.loads(row["raw_json"])
        document["_caduceus"]["resource_ids"] = ["a", "b"]
        key = _key(["Observation", row["code_system"], row["code"], row["effective_at"], [None, None], row["unit"], None])
        vault.execute("UPDATE observation SET value_text=NULL,dedupe_key=?,raw_json=? WHERE id=?", (key, json.dumps(document), row["id"]))
    chart(titer("a", **GONE), titer("b", **GONE))
    blank = titer("a")
    del blank["valueRatio"]
    for older in (titer("a"), blank):  # an older copy without its value doesn't come back as an empty entry either
        chart(older, lab(90))
        with open_vault() as vault:
            assert vault.execute("SELECT value_text FROM observation WHERE code='5048-4'").fetchall() == []


def test_the_withdrawal_can_arrive_before_the_older_file(chart):
    chart(lab(250, **GONE))
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_a_withdrawal_that_only_gives_the_address_is_remembered_for_the_result_it_removed(chart):
    base = "https://one.example"
    chart(lab(250), base=base)
    chart({"resourceType": "Observation", "id": "o1", **GONE}, base=base)
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"), base=base)
    assert values(chart) == [90]


def test_a_newer_version_is_shown_again_and_an_older_one_is_not(chart):
    chart(dated(lab(250), 1))
    chart(dated(lab(250, **GONE), 5))
    chart(dated(lab(250), 3), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]
    chart(dated(lab(250), 7))
    assert values(chart) == [90, 250]
    chart(lab(250, **GONE))  # the second withdrawal has no date; the version it removed has
    chart(dated(lab(250), 7), lab(91, rid="o3", when="2025-03-02"))
    assert values(chart) == [90, 91]


@pytest.mark.parametrize("status", ["final", "corrected"])
def test_a_withdrawal_from_an_older_file_does_not_keep_the_newer_version_away(chart, status):
    valid = dated(lab(250, status=status), 7)
    chart(valid)
    chart(dated(lab(250, **GONE), 5))
    chart(valid, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90, 250]


def test_another_hospital_with_the_same_short_id_keeps_its_result(chart):
    chart(lab(250, rid="1"))
    chart(lab(250, rid="1", **GONE))
    chart(lab(95, rid="1", when="2025-04-04"), lab(4.1, "2823-3", rid="1", unit="mmol/L", name="Potassium"))
    assert values(chart) == [95]
    assert [p["value"] for p in chart.ask("potassium")["points"]] == [4.1]


def test_two_hospitals_with_full_addresses_are_kept_apart(chart):
    chart(lab(250), base="https://one.example")
    chart(lab(250, **GONE), base="https://one.example")
    chart(lab(250), base="https://two.example")
    assert values(chart) == [250]


def test_the_same_result_from_another_record_stays(chart):
    chart(lab(100, rid="a"), lab(100, rid="b"))
    chart(lab(100, rid="a", **GONE))
    chart(lab(100, rid="a"), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90, 100]


def test_a_cancelled_test_can_still_be_done(chart):
    chart(lab(100, status="cancelled"))
    chart(lab(100))
    assert values(chart) == [100]
    chart(lab(100, status="cancelled"))
    chart(lab(100), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_the_answer_says_that_a_withdrawn_result_was_left_out(chart):
    chart(lab(250, **GONE))
    chart(lab(250))
    answer = chart.ask("glucose")
    assert not answer.get("points") and "marked as cancelled or entered in error" in json.dumps(answer)


def test_only_a_hash_is_kept(chart):
    chart(lab(250, rid="patient-smith-7", **GONE))
    with open_vault() as vault:
        [row] = vault.execute("SELECT * FROM settings WHERE key LIKE 'fhir_withdrawn:%'").fetchall()
    assert "smith" not in str(tuple(row)) and "250" not in row["value_json"] and "lucose" not in str(tuple(row))


@pytest.mark.parametrize("code", ["2345-7", None])
def test_a_replay_finds_the_withdrawals_of_earlier_imports(chart, code):
    from caduceus.health import replay

    result = lab(250, code)
    chart(result)
    chart({**result, **GONE})
    with open_vault() as vault:  # as a version that did not remember it left the vault
        vault.execute("DELETE FROM settings WHERE key='clinical_replay' OR key LIKE 'fhir_withdrawn:%'")
        vault.execute("UPDATE import_run SET started_at='2020-01-0'||id||'T00:00:00Z',finished_at='2020-01-0'||id||'T00:00:01Z'")
        vault.commit()
        assert replay.replay(vault)["status"] == "done"
        assert vault.execute("SELECT count(*) FROM settings WHERE key LIKE 'fhir_withdrawn:%'").fetchone()[0] == 1
    chart(result, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_the_import_counts_what_it_left_out(chart):
    chart(lab(250, **GONE))
    chart(lab(250))
    with open_vault() as vault:
        counts = json.loads(vault.execute("SELECT counts_json FROM import_run ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert counts["skipped:Observation:withdrawn"] == 1 and counts["observation"] == 0


# A valid result must not be hidden: only exactly what was withdrawn stays away

@pytest.mark.parametrize("valid", [lab(120), lab(120, status="corrected"), dated(lab(120), 1), lab(250, status="corrected"),
                                   lab(250, when="2025-01-03")], ids=["final", "corrected", "older", "same-value-corrected", "other-day"])
@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_another_value_time_or_a_correction_after_an_undated_withdrawal_is_shown(chart, valid, base):
    chart(lab(250), base=base)
    chart(lab(250, **GONE), base=base)
    chart(valid, base=base)
    assert len(values(chart)) == 1


def test_withdrawal_and_new_value_in_one_file(chart):
    chart(lab(250, **GONE), lab(120))
    assert values(chart) == [120]


def other(n):
    """Something new, so that the same record can be imported again."""
    return lab(80 + n, rid=f"n{n}", when=f"2025-03-{n:02d}")


@pytest.mark.parametrize("base", [None, "https://one.example"])
@pytest.mark.parametrize("valid", [lab(120), lab(120, status="corrected"), dated(lab(120), 9)], ids=["final", "corrected", "dated"])
def test_a_withdrawal_of_an_older_value_does_not_hide_the_valid_one_for_good(chart, valid, base):
    chart(valid, base=base)
    chart(lab(250, **GONE), base=base)  # from an older file; whether it is older can't be known
    chart(valid, other(1), base=base)
    assert values(chart) == [81, 120]


@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_a_file_with_both_versions_shows_the_valid_one_every_time(chart, base):
    for n in range(1, 5):
        chart(lab(250, **GONE), lab(120), other(n), base=base)
        assert 120 in values(chart) and 250 not in values(chart)


def test_a_value_that_is_dated_before_the_withdrawal_stays_away(chart):
    """The record had 250, then 120, then it was withdrawn; the withdrawal repeats only the last value."""
    chart(dated(lab(250), 1))
    chart(dated(lab(120, **GONE), 5))
    chart(dated(lab(250), 1), other(1))
    assert values(chart) == [81]


def pressure(high, low, **more):
    part = lambda code, name, value: {"code": {"coding": [{"system": "http://loinc.org", "code": code}], "text": name},
                                      "valueQuantity": {"value": value, "unit": "mmHg"}}
    return {"resourceType": "Observation", "id": "bp", "status": "final", "effectiveDateTime": "2025-01-02T09:00:00Z",
            "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9"}], "text": "Blood pressure"},
            "component": [part("8480-6", "Systolic blood pressure", high), part("8462-4", "Diastolic blood pressure", low)], **more}


def test_a_panel_sent_again_with_one_new_value_is_shown_whole(chart):
    chart(pressure(120, 80))
    chart(pressure(120, 80, **GONE))
    chart(pressure(120, 80), other(1))
    stored = lambda: sorted(r[0] for r in open_vault().execute("SELECT value_num FROM observation WHERE unit='mmHg'"))
    assert stored() == []
    with open_vault() as vault:
        counts = json.loads(vault.execute("SELECT counts_json FROM import_run ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert counts["skipped:Observation:withdrawn"] == 1  # one record, not its two parts
    chart(pressure(120, 85))
    assert stored() == [85, 120]


def test_a_panel_with_a_protected_part_lets_only_that_part_in(chart):
    """A report that links to the panel is hidden only while its protected part is on file."""
    def checkup(score, weight, **more):
        part = lambda code, name, value: {"code": {"coding": [{"system": "http://loinc.org", "code": code}], "text": name},
                                          "valueQuantity": {"value": value, "unit": "1"}}
        return {"resourceType": "Observation", "id": "c1", "status": "final", "effectiveDateTime": "2025-01-02",
                "code": {"text": "Check-up"}, "component": [part("44249-1", "PHQ-9", score), part("29463-7", "Weight", weight)], **more}

    stored = lambda: sorted(r[0] for r in open_vault().execute("SELECT value_num FROM observation WHERE unit='1'"))
    chart(checkup(12, 70))
    chart(checkup(12, 70, **GONE))
    assert stored() == []
    chart(checkup(12, 70), other(1))
    assert stored() == [12]
    chart(checkup(13, 70))
    assert stored() == [12, 13, 70]


def test_a_protected_result_that_is_let_in_is_not_counted_as_left_out(chart):
    score = lab(12, "44249-1", rid="p1", unit="1", name="PHQ-9")
    chart(score)
    chart({**score, **GONE})
    chart(score, other(1))
    with open_vault() as vault:
        counts = json.loads(vault.execute("SELECT counts_json FROM import_run ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert "skipped:Observation:withdrawn" not in counts and counts["observation"] == 2


@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_a_server_that_dates_everything_with_the_day_of_the_export(chart, base):
    """Each month's file holds the withdrawn 250 and the valid 120, both with that month's date."""
    for month in range(1, 5):
        chart(dated(lab(250, **GONE), month), dated(lab(120), month), other(month), base=base)
        assert 120 in values(chart) and 250 not in values(chart)


@pytest.mark.parametrize("words", ["Entered in error", "CANCELED", "Test not performed"])
@pytest.mark.parametrize("status", ["entered-in-error", "cancelled"])
def test_words_in_place_of_the_number_name_no_other_value(chart, words, status):
    gone = {**lab(250, status=status), "valueString": words}
    del gone["valueQuantity"]
    chart(lab(250))
    chart(gone)
    chart(lab(250), other(1))
    assert values(chart) == [81]


def test_a_number_with_a_sign_is_another_value(chart):
    gone = {**lab(250, **GONE), "valueString": "<5"}
    del gone["valueQuantity"]
    chart(lab(120))
    chart(gone)
    chart(lab(120), other(1))
    assert values(chart) == [81, 120]


def test_a_withdrawn_panel_with_an_empty_part_stays_away(chart):
    """The withdrawal comes first, and the pulse was not measured."""
    pulse = {"code": {"coding": [{"system": "http://loinc.org", "code": "8867-4"}], "text": "Heart rate"},
             "dataAbsentReason": {"text": "not performed"}}
    whole, gone = pressure(120, 80), pressure(120, 80, **GONE)
    whole["component"].append(pulse)
    gone["component"].append(pulse)
    chart(gone)
    chart(whole, other(1))
    with open_vault() as vault:
        assert vault.execute("SELECT count(*) FROM observation WHERE unit='mmHg'").fetchone()[0] == 0


@pytest.mark.parametrize("named", [0, 1])
@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_a_withdrawal_that_does_not_name_all_parts_of_a_panel_on_file_takes_all_of_it(chart, base, named):
    gone = pressure(120, 80, **GONE)
    gone["component"] = gone["component"][:named]
    chart(pressure(120, 80), base=base)
    chart(gone, base=base)
    chart(pressure(120, 80), other(1), base=base)
    with open_vault() as vault:
        assert vault.execute("SELECT count(*) FROM observation WHERE unit='mmHg'").fetchone()[0] == 0


def test_a_preliminary_result_that_was_cancelled_can_become_final(chart):
    chart(lab(130, status="preliminary"))
    chart(lab(130, status="cancelled"))
    chart(lab(130))
    assert values(chart) == [130]


def test_a_withdrawal_never_marks_another_test_with_the_same_short_id(chart):
    potassium = lab(4.1, "2823-3", rid="1", unit="mmol/L", name="Potassium")
    chart(potassium)
    chart(lab(250, rid="1", **GONE))
    chart(potassium, lab(90, rid="o2", when="2025-03-01"))
    assert [p["value"] for p in chart.ask("potassium")["points"]] == [4.1]


@pytest.mark.parametrize("code", [{"coding": {"code": "2345-7"}}, {"coding": ["2345-7"]}, {"coding": [None]}, "2345-7", ["2345-7"], 7])
def test_a_withdrawal_with_an_unreadable_test_still_withdraws(chart, code):
    chart(lab(250))
    chart({**lab(250, **GONE), "code": code}, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


@pytest.mark.parametrize("value", [
    {"valueString": 250}, {"valueString": 2.5}, {"valueString": True}, {"valueString": ["250"]}, {"valueString": {"a": 1}},
    {"valueCodeableConcept": {"text": 5}}, {"valueCodeableConcept": {"coding": [{"display": 5}]}}, {"valueCodeableConcept": 5},
    {"valueQuantity": 250}, {"valueQuantity": {"value": "x"}}, {"valueQuantity": {"value": [1]}}, {"valueRatio": 1}, {"valueRange": [2]}])
@pytest.mark.parametrize("base", [None, "https://one.example"])
def test_a_withdrawal_with_an_unreadable_value_still_withdraws(chart, value, base):
    gone = {**lab(250, **GONE), **value}
    if "valueQuantity" not in value:
        del gone["valueQuantity"]
    chart(lab(250), base=base)
    chart(gone, other(1), base=base)
    assert values(chart) == [81]


@pytest.mark.parametrize("code", [["85354-9"], {"a": 1}, 85354])
def test_a_panel_with_an_unreadable_code_can_be_withdrawn(chart, code):
    panel = pressure(120, 80)
    panel["code"]["coding"][0]["code"] = code
    chart(panel)
    chart({**pressure(120, 80, **GONE), "component": []})
    with open_vault() as vault:
        assert vault.execute("SELECT count(*) FROM observation WHERE unit='mmHg'").fetchone()[0] == 0


def test_true_in_place_of_the_number_names_no_other_value(chart):
    gone = {**lab(250, **GONE), "valueString": True}
    del gone["valueQuantity"]
    chart(lab(250))
    chart(gone)
    chart(lab(250), other(1))
    assert values(chart) == [81]


def test_no_error_while_working_out_what_to_remember_undoes_a_withdrawal(chart, monkeypatch):
    from caduceus.health import fhir

    def unreadable(document):
        raise TypeError("any kind of unexpected content")

    chart(lab(250))
    with monkeypatch.context() as patch:
        patch.setattr(fhir, "_stored_part", unreadable)
        chart(lab(250, **GONE))
    assert values(chart) == []


def test_a_database_error_while_remembering_stops_the_import(chart, monkeypatch):
    """The result then stays on file as it was, instead of going without a memory of it."""
    import sqlite3

    from caduceus.health import fhir

    def full(*args):
        raise sqlite3.OperationalError("database or disk is full")

    chart(lab(250))
    with monkeypatch.context() as patch:
        patch.setattr(fhir, "keep_withdrawal", full)
        with pytest.raises(AssertionError, match="failed"):  # chart expects every import to succeed
            chart(lab(250, **GONE))
    assert values(chart) == [250]


def test_an_unreadable_component_does_not_undo_a_withdrawal(chart):
    chart(lab(250))
    chart({**lab(250, **GONE), "component": [{"code": {"coding": ["q"]}}, "x", None]}, lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_a_report_that_links_to_a_withdrawn_sensitive_result_stays_hidden(chart):
    score = {**lab(18, "44261-6", rid="p1", unit="{score}", name="PHQ-9 total score")}
    report = {"resourceType": "DiagnosticReport", "id": "r1", "status": "final", "effectiveDateTime": "2025-01-02",
              "code": {"text": "Visit panel"}, "conclusion": "Score 18, follow up in two weeks", "result": [{"reference": "Observation/p1"}]}
    chart.ctx.config["hidden_categories"] = ["mental_health"]
    chart({**score, **GONE})
    chart(score, report)
    assert "follow up in two weeks" not in json.dumps(ops.search_tool(chart.ctx, {"kinds": ["report"]}))


def test_only_dates_are_kept_from_the_withdrawal(chart):
    chart(lab(250, issued="Jane Smith glucose 250", **GONE))
    with open_vault() as vault:
        [row] = vault.execute("SELECT * FROM settings WHERE key LIKE 'fhir_withdrawn:%'").fetchall()
    assert "Jane" not in row["value_json"]
