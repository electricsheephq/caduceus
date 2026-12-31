"""A number that a hospital sent without a unit is listed and says so; it never joins the results that have one."""
import json
import re
from pathlib import Path

from test_records_truth import chart, lab  # noqa: F401

from caduceus import ops

LDL = "13457-7"


def whole(value, when, rid, code=LDL, name="LDL", **more):
    return lab(0, code, when, name=name, rid=rid, valueQuantity=None, valueInteger=value, **more)


def without_unit(reply):
    return [(p["date"], p["value"], p["unit"]) for p in reply["unplotted_points"] if p.get("unit_note") == "recorded without a unit"]


def test_it_is_listed_beside_the_series_and_never_in_it(chart):  # noqa: F811
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), lab(110, LDL, "2024-02-02", name="LDL", rid="b"), whole(166, "2024-03-02", "c"))
    reply = chart.ask("LDL")
    assert [p["value"] for p in reply["points"]] == [100, 110] and reply["unit"] == "mg/dL"
    assert without_unit(reply) == [("2024-03-02", 166, None)] and reply["other_units"] == {"unknown": 1}
    assert not any("unit_note" in p for p in reply["points"])


def test_more_numbers_without_a_unit_than_with_one_do_not_decide(chart):  # noqa: F811
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), *[whole(5 + i, f"2024-0{i + 2}-02", f"w{i}") for i in range(3)])
    reply = chart.ask("LDL")
    assert [p["value"] for p in reply["points"]] == [100] and [p[1] for p in without_unit(reply)] == [5, 6, 7]


def test_it_does_not_decide_against_results_with_a_sign_only(chart):  # noqa: F811
    """"<5 mg/L" has no plain number, but it is the only result whose unit is known."""
    signed = {"valueQuantity": {"value": 5, "comparator": "<", "unit": "mg/dL"}}
    chart(whole(166, "2024-01-02", "a"), lab(0, LDL, "2024-02-02", name="LDL", rid="b", **signed), whole(12, "2024-03-02", "c"))
    reply = chart.ask("LDL")
    assert [(p["value_text"], p["unit"]) for p in reply["points"]] == [("<5", "mg/dL")] and reply["unit"] == "mg/dL"
    assert [p[1] for p in without_unit(reply)] == [166, 12] and reply["other_units"] == {"unknown": 2}
    page = chart.page()
    assert "<5 mg/dL" in page and "166 (no unit)" in page


def test_if_none_has_a_unit_they_are_the_series(chart):  # noqa: F811
    chart(whole(3, "2024-01-02", "a", "72514-3", "Pain score"), whole(8, "2024-02-02", "b", "72514-3", "Pain score"))
    reply = chart.ask("72514-3")
    assert [p["value"] for p in reply["points"]] == [3, 8] and reply["unit"] in (None, [], "") and not without_unit(reply)
    assert "no unit" not in chart.page()


def test_a_glucose_without_a_unit_is_never_converted(chart):  # noqa: F811
    chart(lab(5.0, "2345-7", "2024-01-02", "mmol/L", "Glucose", "a"), whole(9, "2024-02-02", "b", "2345-7", "Glucose"))
    reply = chart.ask("2345-7")
    assert [round(p["value"], 2) for p in reply["points"]] == [90.08] and without_unit(reply) == [("2024-02-02", 9, None)]


def test_the_dates_asked_for_hold_for_it_too(chart):  # noqa: F811
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), whole(166, "2024-03-02", "c"), whole(170, "2023-03-02", "d"))
    assert without_unit(chart.ask("LDL", start="2024-01-01")) == [("2024-03-02", 166, None)]


def test_the_brief_lists_it_and_keeps_it_out_of_the_chart(chart):  # noqa: F811
    svg = lambda: re.search("(?s)<svg.*?</svg>", chart.page(raw=True))[0]
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), lab(110, LDL, "2024-02-02", name="LDL", rid="b"))
    before = svg()
    chart(whole(900, "2024-03-02", "c"))
    page = chart.page()
    assert svg() == before and "2024-03-02 900 (no unit)" in page and "with no unit" not in page
    assert "Not in the chart: 1 recorded without a unit." in page
    chart(lab("<5", LDL, "2024-04-02", name="LDL", rid="d"))
    assert "Not in the chart: 1 recorded with a sign or in words; 1 recorded without a unit." in chart.page()


def test_its_range_is_not_called_another_unit(chart):  # noqa: F811
    limits = [{"low": {"value": 70, "unit": "mg/dL"}, "high": {"value": 99, "unit": "mg/dL"}}]
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a", referenceRange=limits), whole(166, "2024-03-02", "c", referenceRange=limits))
    page = chart.page()
    assert "100 mg/dL 70 to 99" in page and "166 (no unit) not comparable: the result has no unit" in page and "different units" not in page


def test_the_session_plan_gives_it_no_unit(chart):  # noqa: F811
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), whole(166, "2024-03-02", "c"))
    plan = ops.capture_tool(chart.ctx, {"op": "session_plan"})
    text = json.dumps(plan) + "".join(Path(plan[k]).read_text(encoding="utf-8") for k in ("path",) if k in plan)
    assert "166" in text and "166 mg/dL" not in text and "166.0 mg/dL" not in text


def test_hidden_it_is_only_counted(chart):  # noqa: F811
    chart(lab(100, LDL, "2024-01-02", name="LDL", rid="a"), whole(166, "2024-03-02", "c"))
    chart.ctx.config["hidden_categories"] = ["records"]
    reply = chart.trend(op="labs", lab=LDL)
    assert reply["withheld"] == 2 and "166" not in str(reply)
