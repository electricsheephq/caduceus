"""A result that a hospital withdrew stays gone when an older file is imported later. All data is invented."""
import json

import pytest

from caduceus.core.db import open_vault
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


def test_the_withdrawal_can_arrive_before_the_older_file(chart):
    chart(lab(250, **GONE))
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_a_withdrawal_that_only_gives_the_id_is_remembered_for_the_result_it_removed(chart):
    chart(lab(250))
    chart({"resourceType": "Observation", "id": "o1", **GONE})
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_the_value_before_a_correction_does_not_return_either(chart):
    chart(lab(250))
    chart(lab(150, status="corrected"))
    chart(lab(150, **GONE))
    chart(lab(250), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]


def test_a_newer_version_is_shown_again_and_an_older_one_is_not(chart):
    chart(dated(lab(250), 1))
    chart(dated(lab(250, **GONE), 5))
    chart(dated(lab(250), 3), lab(90, rid="o2", when="2025-03-01"))
    assert values(chart) == [90]
    chart(dated(lab(120), 7))
    assert values(chart) == [90, 120]
    chart(dated(lab(250, **GONE), 9))
    chart(dated(lab(120), 7), lab(91, rid="o3", when="2025-03-02"))
    assert values(chart) == [90, 91]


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
