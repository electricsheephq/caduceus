"""A lab value, range or medication in an answer or the brief is what the record says, or the answer says what differs."""
import html
import json
import re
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
