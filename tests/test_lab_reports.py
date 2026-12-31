"""op=lab_report: a report is read, shown for checking, and saved only as far as the user confirmed it. Made-up reports only."""
import json
import re
import sqlite3
import subprocess
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from caduceus import ops, tools
from caduceus.core import jobs
from caduceus.core.db import open_vault, write_txn
from caduceus.core.policy import Category, Policy
from caduceus.health import fhir, labreport
from typed_commands import with_code

mac = pytest.mark.skipif(not labreport.mac_available(), reason="needs macOS")
TABLE = [("Glucose", "107 H", "mg/dL", "70 - 99"), ("Hemoglobin A1c", "5.4", "%", "4.0 - 5.6"),
         ("Potassium", "3.2 L", "mmol/L", "3.5 - 5.1"), ("TSH", "<0.40 L", "mIU/L", "0.40 - 4.50"),
         ("eGFR", "88", "mL/min/1.73 m2", ">60"), ("Nitrite", "Negative", "", "Negative")]
ROWS = [{"name": n, "value": v.split()[0], "flag": (v.split() + [None])[1], "unit": u or None, "range": r} for n, v, u, r in TABLE]


def pdf(path, table=TABLE, collected="Collected: 2025-03-14", hidden=None, size=13):
    """A one-page PDF. With *hidden*, the visible letters are drawn first and an invisible text layer says something else."""
    lines = [(60, 740, "EXAMPLE LABORATORY (made up)"), (60, 715, collected)]
    rows = lambda t: [(x, 670 - 30 * i, cell) for i, row in enumerate(t) for x, cell in zip((60, 230, 320, 450), row) if cell]
    draw = lambda items, mode: "".join(f"BT {mode} Tr /F1 {size} Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in items)
    # The visible text of a "scan" is outlined, which still counts as text; so a scan is made from a picture instead (scan()).
    stream = zlib.compress(draw(lines + rows(table), 0).encode())
    parts = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
             b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
             b"<</Length %d/Filter/FlateDecode>>stream\n%s\nendstream" % (len(stream), stream),
             b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    path.write_bytes(assemble(parts))
    return path


def assemble(parts):
    out, at = b"%PDF-1.4\n", []
    for number, body in enumerate(parts, 1):
        at.append(len(out))
        out += b"%d 0 obj%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % x for x in at)
    return out + b"xref\n0 %d\n0000000000 65535 f \n%strailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % (
        len(at) + 1, table, len(at) + 1, len(out))


def drawn(path, *pages, size=11):
    """A PDF with real text at given places: each page is a list of (x, y, text), y counted from the bottom of 792."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    parts = [b"<</Type/Catalog/Pages 2 0 R>>", f"<</Type/Pages/Kids[{kids}]/Count {len(pages)}>>".encode(),
             b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    for i, page_ in enumerate(pages):
        escaped = [(x, y, t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")) for x, y, t in page_]
        stream = "".join(f"BT /F1 {size} Tf {x} {y} Td ({t}) Tj ET\n" for x, y, t in escaped).encode("latin-1")
        parts += [f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents {5 + 2 * i} 0 R/Resources<</Font<</F1 3 0 R>>>>>>".encode(),
                  b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream)]
    path.write_bytes(assemble(parts))
    return path


def table_at(rows, top=640, xs=(60, 230, 320, 450), step=26):
    return [(x, top - step * i, cell) for i, row in enumerate(rows) for x, cell in zip(xs, row) if cell]


def picture(source, target, *how):
    subprocess.run(["sips", "-s", "format", target.suffix[1:].replace("jpg", "jpeg"), "-Z", "2200", *how, str(source), "--out", str(target)],
                   check=True, capture_output=True)
    return target


def scan(jpeg, path, layer=None):
    """A PDF that holds only a picture, or a picture with an invisible text layer, as scanners make them."""
    data = jpeg.read_bytes()
    mark = re.search(rb"\xff[\xc0\xc2]\x00.\x08(..)(..)", data, re.S)
    tall, wide = (int.from_bytes(mark[i], "big") for i in (1, 2))
    text = "".join(f"BT 3 Tr /F1 13 Tf {x} {y} Td ({t}) Tj ET\n" for x, y, t in layer or [])
    stream = f"q 612 0 0 792 0 0 cm /I Do Q\n{text}".encode()
    path.write_bytes(assemble([
        b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>/XObject<</I 6 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(stream), stream), b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        b"<</Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace/DeviceRGB/BitsPerComponent 8/Filter/DCTDecode/Length %d>>"
        b"stream\n%s\nendstream" % (wide, tall, len(data), data)]))
    return path


def page(table, how="text", collected="Collected: 2025-03-14", seen=None):
    """What the Mac's reader returns for one page."""
    def pieces(rows):
        return [[collected, 0.1, 0.1, 0.02, 0]] + [[cell, x, 0.2 + 0.04 * i, 0.02, 0] for i, row in enumerate(rows)
                                                  for x, cell in zip((0.1, 0.4, 0.55, 0.75), row) if cell]
    return {"page": 1, "how": how, "lines": pieces(table), **({"seen": pieces(seen or table)} if how == "text" else {})}


@pytest.fixture
def report(fake_ctx, tmp_path, monkeypatch):
    """Call op=lab_report on a file whose reading on the Mac is given; nothing else may be asked."""
    fake_ctx.config["lab_reports"] = "both"
    monkeypatch.setattr(fake_ctx, "dispatch_tool", lambda *a, **k: pytest.fail(f"Caduceus called the tool {a}"))
    path, read = tmp_path / "my report.pdf", {"pages": [page(TABLE)], "total": 1}
    path.write_bytes(b"%PDF-1.4 made up")
    monkeypatch.setattr(labreport, "mac_available", lambda: True)
    monkeypatch.setattr(labreport, "read_on_mac", lambda *_: json.loads(json.dumps(read)))

    def call(**args):
        if "ref" not in args:
            args.setdefault("path", str(path))
        return json.loads(tools.make_handler("caduceus_capture", fake_ctx)({"op": "lab_report", **args}))
    call.read, call.ctx, call.path = read, fake_ctx, path
    return call


def stored():
    with closing(open_vault()) as vault:
        return {r["name"]: dict(r) for r in vault.execute("SELECT * FROM observation")}


def take_out(report, ref):
    """What the user types to take a report out again."""
    return with_code(lambda line: tools.command(report.ctx, line), f"remove {ref}")


def by_name(answer):
    return {line["name"]: line for line in answer["lines"]}


# ---------------------------------------------------------------- one line

@pytest.mark.parametrize("text, expected", [
    ("Glucose 107 H mg/dL 70 - 99", ("Glucose", "107", "High", "mg/dL", "70 - 99")),
    ("Glucose 107H 70-99 mg/dL", ("Glucose", "107", "High", "mg/dL", "70-99")),
    ("eGFR 88 mL/min/1.73 m2 >60", ("eGFR", "88", None, "mL/min/1.73 m2", ">60")),
    ("LDL Chol Calc (NIH) 01 98 mg/dL 0-99", ("LDL Chol Calc (NIH)", "98", None, "mg/dL", "0-99")),
    ("Glucose 95 mg/dL 70-99 01", ("Glucose", "95", None, "mg/dL", "70-99")),
    ("LDL-CHOLESTEROL 98 mg/dL (calc) <100", ("LDL-CHOLESTEROL", "98", None, "mg/dL (calc)", "<100")),
    ("25 OH Vitamin D 33 ng/mL 30-100", ("25 OH Vitamin D", "33", None, "ng/mL", "30-100")),
    ("WBC 6.1 x10E3/uL 3.4-10.8", ("WBC", "6.1", None, "x10E3/uL", "3.4-10.8")),
    ("Nitrite Negative Negative", ("Nitrite", "Negative", None, None, "Negative")),
    ("pH 7.41 7.35-7.45", ("pH", "7.41", None, None, "7.35-7.45")),
    ("HIV Ag/Ab Not Reactive Non-Reactive", ("HIV Ag/Ab", "Not Reactive", None, None, "Non-Reactive")),
    ("Sickle Cells Not Present Absent", ("Sickle Cells", "Not Present", None, None, "Absent")),
    ("Appearance Slightly Cloudy Clear", ("Appearance", "Slightly Cloudy", None, None, "Clear")),
    ("Color Dark Yellow Yellow", ("Color", "Dark Yellow", None, None, "Yellow")),
    ("Lyme Ab Weakly Positive Negative", ("Lyme Ab", "Weakly Positive", None, None, "Negative")),
    ("HPV Non Detected Not Detected", ("HPV", "Non Detected", None, None, "Not Detected")),
    ("Lipoprotein (a) 12 nmol/L <75", ("Lipoprotein (a)", "12", None, "nmol/L", "<75")),
    ("Lp (a) 20 nmol/L <75", ("Lp (a)", "20", None, "nmol/L", "<75")),
    ("Influenza (A) Negative Negative", ("Influenza (A)", "Negative", None, None, "Negative")),
    ("Troponin I 0.012 ng/mL <0.04", ("Troponin I", "0.012", None, "ng/mL", "<0.04")),
    ("TSH 1.230 uIU/mL 0.450-4.500", ("TSH", "1.230", None, "uIU/mL", "0.450-4.500")),
    ("Influenza A Not Detected Not Detected", ("Influenza A", "Not Detected", None, None, "Not Detected")),
    ("Free Kappa Light Chains 12.1 mg/L 3.3-19.4", ("Free Kappa Light Chains", "12.1", None, "mg/L", "3.3-19.4")),
    ("Vitamin A 45.2 ug/dL 20.1-62.0", ("Vitamin A", "45.2", None, "ug/dL", "20.1-62.0")),
    ("Immunoglobulin A 200 mg/dL 87-352", ("Immunoglobulin A", "200", None, "mg/dL", "87-352")),
    ("Prothrombin Time 11.0 sec 9.1-12.0", ("Prothrombin Time", "11.0", None, "sec", "9.1-12.0")),
    ("Rheumatoid Factor 9 IU/mL <14", ("Rheumatoid Factor", "9", None, "IU/mL", "<14")),
    ("Neutrophils 55 % Not Estab.", ("Neutrophils", "55", None, "%", "Not Estab.")),
    ("Specific Gravity 1.015 1.005-1.030", ("Specific Gravity", "1.015", None, None, "1.005-1.030")),
    ("Hep C Ab 0.1 s/co ratio 0.0-0.9", ("Hep C Ab", "0.1", None, "s/co ratio", "0.0-0.9")),
    ("Albumin/Creat Ratio 12 mg/g creat 0-29", ("Albumin/Creat Ratio", "12", None, "mg/g creat", "0-29")),
    ("eGFR If NonAfricn Am 88 mL/min/1.73 >59", ("eGFR If NonAfricn Am", "88", None, "mL/min/1.73", ">59")),
    ("LDL Cholesterol 130* <100 mg/dL", ("LDL Cholesterol", "130", "Abnormal", "mg/dL", "<100")),
    ("C-Reactive Protein 12.3(H) <10.0 mg/L", ("C-Reactive Protein", "12.3", "High", "mg/L", "<10.0")),
    ("Protein, UA 2+ (A) Negative mg/dL", ("Protein, UA", "2+", "Abnormal", "mg/dL", "Negative")),
    ("Protein Negative Negative/Trace", ("Protein", "Negative", None, None, "Negative/Trace")),
    ("Troponin T .09 H ng/mL <0.05", ("Troponin T", ".09", "High", "ng/mL", "<0.05")),
    ("Base Excess -2.1 mmol/L -2.5-2.5", ("Base Excess", "-2.1", None, "mmol/L", "-2.5-2.5")),
    ("Albumin excretion 25 mg/24 h <30", ("Albumin excretion", "25", None, "mg/24 h", "<30")),
    ("Glucose 01 107 High 95 01/02/2024 mg/dL 70-99", ("Glucose", "107", "High", "mg/dL", "70-99")),
    ("GLUCOSE 95 65-99 mg/dL EN", ("GLUCOSE", "95", None, "mg/dL", "65-99")),
    ("Sed Rate 12 mm/hr < OR = 20", ("Sed Rate", "12", None, "mm/hr", "<=20")),
    ("CA 19-9 12 U/mL 0-35", ("CA 19-9", "12", None, "U/mL", "0-35")), ("Vitamin B 12 450 pg/mL 200-900", ("Vitamin B 12", "450", None, "pg/mL", "200-900")),
])
def test_a_printed_line_is_taken_apart(text, expected):
    line = labreport.parse_line(text)
    assert tuple(line[k] for k in ("name", "value", "flag", "unit", "range")) == expected
    assert [w for w in labreport.doubts(line, False) if w != "no unit"] == []


@pytest.mark.parametrize("text", ["Patient age 45 years", "Page 1 of 3", "Date of birth 01/02/1980", "Phone 555 1234 ext/2",
                                  "Glucose 95 70-99 mg/dL 101 2024-01-01", "Reference 70-99 mg/dL",
                                  "Glucose 95 101 mg/dL 70-99", "LDL-CHOLESTEROL SEE NOTE: <100 mg/dL (calc)", "Potassium TNP 4.4 mmol/L 3.5-5.2",
                                  "Base Excess - 2.1 mmol/L -2-2", "HIV-1 RNA less than 20 copies/mL", "Glucose HIGH 80 mg/dL 70-99",
                                  "Glucose * 95 mg/dL 70-99", "Glucose (H) 107 mg/dL 70-99", "Glucose [L] 60 mg/dL 70-99",
                                  "Potassium Hemolyzed 4.4 mmol/L 3.5-5.2", "Potassium Not Performed 4.4 mmol/L 3.5-5.2", "Potassium DNR 4.4 mmol/L 3.5-5.2",
                                  "Potassium Invalid 4.4 mmol/L 3.5-5.2", "Potassium Clotted 4.4 mmol/L 3.5-5.2", "Glucose Lipemic 95 mg/dL 70-99", "Glucose Lipaemic 95 mg/dL 70-99",
                                  "Potassium Insufficient 4.4 mmol/L 3.5-5.2", "THC Presumptive Positive Negative", "Appearance Sl Cloudy Clear",
                                  "Protein, UA (A) 2+ Negative", "LDL Unable to calculate 120 mg/dL <100", "Glucose 107 mg/dL 70-99 CH",
                                  "Glucose 107 mg/dL 70-99 ABN", "RF 45 IU/mL <14 POS", "Glucose 107 mg/dL 70-99 TNP", "Glucose 1.2.3x mg/dL 70-99", "Color Yellow Calcium 9.4 mg/dL 8.6-10.2"])
def test_what_is_no_clear_result_is_not_taken_for_one(text):
    assert labreport.parse_line(text) is None


@pytest.mark.parametrize("text, reason", [
    ("Deficiency <20 ng/mL", "explanation"), ("Optimal: > or = 30 ng/mL", "explanation"), ("Reference range: <100 mg/dL", "explanation"),
    ("Therapeutic target <70 mg/dL", "explanation"), ("High risk >3.0 mg/L", "explanation"), ("Prediabetes 5.7 % 5.7-6.4", "explanation"),
    ("HDL-C <100 mg/dL", "may be the normal range"), ("Platelets 250.000 /uL 150.000-400.000", "point can mean thousands"),
    ("Leukocytes 6.500 /uL 4.000-10.000", "point can mean thousands"), ("Glucose 95 N/A 70-99", "unknown unit"),
    ("Platelets 250.000 cells/uL 150.000-400.000", "point can mean thousands"), ("Platelets 250.000 cel/mm3 150.000-400.000", "point can mean thousands"),
    ("Leukocytes 6.500 4.000-10.000", "point can mean thousands"), ("CK 1.250 U/L <190", "point can mean thousands"),
    ("CK 1.250* U/L <190", "point can mean thousands"), ("NT-proBNP 1.250 pg/mL <125", "point can mean thousands"),
    ("Ferritin 1.250 ng/mL 30-400", "point can mean thousands"), ("Leucocitos 6.500 células/µL 4.000-10.000", "point can mean thousands"),
    ("HTLV 1 <0.90 index", "belong to the name"), ("Potassium 3.2 mmol/ L 3.5-5.1", "unknown unit"),
    ("ESR 25 mm/1 h 0-20", "unknown unit"), ("Collagen Type 1 <150 pg/mL", "belong to the name"), ("IgG Subclass 4 <86 mg/dL", "belong to the name"),
    ("Interleukin 6 <2.0 pg/mL", "belong to the name"), ("Vitamin D 3 <4 ng/mL", "belong to the name"), ("CKD Stage 5 <15 mL/min/1.73", "explanation"),
    ("Class 0 <0.10 kU/L", "belong to the name"), ("Tanner Stage 2 1.0-5.0 ng/dL", "explanation"), ("Trimester 1 0.1-4.0 mIU/L", "explanation"),
    ("Day 3 <10 mIU/mL", "belong to the name"), ("Males >50 <4.0 ng/mL", "explanation"), ("LDL SMALL <90 nmol/L", "word may belong"),
    ("Testosterone, 4.5 ng/dL 2.0-9.0", "next row"), ("You should repeat this in 3 months", "unknown unit"),
    ("Platelets 250,000 /uL 150,000-400,000", "comma"), ("Glucose 1321 mg/dL 70-99", "far outside"),
    ("Glucose 85 H mg/dL 70-99", "marked high"), ("Glucose 60 mg/dL 70-99", "not marked")])
def test_a_doubtful_line_says_why(text, reason):
    assert reason in " ".join(labreport.doubts(labreport.parse_line(text)))


def test_the_range_of_an_unseen_value_is_not_the_value():
    assert labreport.parse_line("LDL Cholesterol mg/dL 0 - 129", loose=True) is None


@pytest.mark.parametrize("text, day", [
    ("Collected: 2025-03-14", "2025-03-14"), ("Date Collected: 03/14/2025 08:10", "2025-03-14"), ("Collected 14 Mar 2025", "2025-03-14"),
    ("Collected: March 4, 2025", "2025-03-04"), 
    ("Collected: Received: 03/15/2025", None), ("Date Collected: 08:10 DOB: 05/14/1980", None), ("Collected: 03/14/25 Reported: 03/16/2025", None),
    ("Collected: 3/14/2025 Printed 2025-04-01", "2025-03-14"), ("Collected: 03/04/2025", None), ("Reported: 2025-03-14", None), ("Collected: 2999-01-01", None)])
def test_the_day_is_read_only_if_it_can_mean_one_day(text, day):
    assert labreport.report_date([page(TABLE, collected=text)]) == day


def test_a_hidden_text_layer_with_another_day_leaves_the_day_open():
    text, other = page(TABLE), page(TABLE, collected="Collected: 2024-01-05")
    assert labreport.report_date([text]) == "2025-03-14" and labreport.report_date([{**text, "seen": other["seen"]}]) is None
    assert labreport.report_date([{**text, "seen": page(TABLE, collected="Collected: 2O25-O3-I4")["seen"]}]) == "2025-03-14"  # small print


def test_two_different_days_leave_the_day_open():
    assert labreport.report_date([page(TABLE), page(TABLE, collected="Collected: 2024-01-05")]) is None


# ---------------------------------------------------------------- pages whose layout can deceive

HEAD = [(60, 720, "EXAMPLE LABORATORY (made up)"), (60, 700, "Collected: 2025-03-14")]
BLOOD = [("Sodium", "140", "mmol/L", "135-145"), ("Chloride", "101", "mmol/L", "98-107"), ("Potassium", "4.4", "mmol/L", "3.5-5.1")]
FAR = (60, 200, 280, 370, 460)
LAYOUTS = {
    "a plain table": ([HEAD + table_at(BLOOD)], {"Sodium": "ok", "Chloride": "ok", "Potassium": "ok"}, ""),
    "an empty current column": (
        [HEAD + list(zip(FAR, [666] * 5, ("Test", "Current", "Previous", "Units", "Range"))) + table_at(
            [("Sodium", "140", "139", "mmol/L", "135-145"), ("Vitamin D", "", "22", "ng/mL", "30-100"), ("Potassium", "4.4", "4.1", "mmol/L", "3.5-5.1")],
            640, FAR)], {"Vitamin D": "check"}, "earlier results"),
    "a value in another column, without a header": (
        [HEAD + table_at([(n, v, "", u, r) for n, v, u, r in BLOOD] + [("Vitamin D", "", "22", "ng/mL", "30-100")], 640, FAR)],
        {"Sodium": "ok", "Vitamin D": "check"}, "another column"),
    "half of non-reactive": ([HEAD + table_at([("HIV-1/2 Antibody", "Non-", "", "Non-"), ("Screen", "Reactive", "", "Reactive")], step=13) + table_at(BLOOD, 560)],
                             {"Screen": "check"}, "second half"),
    "half of not detected": ([HEAD + table_at([("HPV 16/18 DNA,", "Not", "", "Not"), ("Genotyping", "Detected", "", "Detected")], step=13) + table_at(BLOOD, 560)],
                             {"Genotyping": "check"}, "second half"),
    "two days on two pages": ([HEAD + table_at(BLOOD), [(60, 700, "Collected: 2024-01-05")] + table_at([("Magnesium", "2.0", "mg/dL", "1.6-2.6")])],
                              {"Sodium": "check", "Magnesium": "check"}, "more than one day"),
    "two days in one row": ([[(60, 700, "Collected: 2024-01-05 2025-03-14")] + table_at(BLOOD)], {"Sodium": "check"}, "more than one day"),
    "two patients": ([HEAD + [(300, 700, "Patient: Jane Example")] + table_at(BLOOD),
                      HEAD + [(300, 700, "Patient: John Sample")] + table_at([("Magnesium", "2.0", "mg/dL", "1.6-2.6")])],
                     {"Sodium": "check", "Magnesium": "check"}, "more than one patient"),
    "two tables side by side": ([HEAD + [(60, 640, "LIPID PANEL"), (60, 614, "Triglycerides")] + table_at(BLOOD[:2], xs=(320, 420, 460, 520))],
                                {"LIPID PANEL Sodium": "check", "Triglycerides Chloride": "check"}, "far apart"),
    "the unit before the value": ([HEAD + table_at([(n, u, v, r) for n, v, u, r in BLOOD])], {"Sodium mmol/L": "check"}, "holds a unit"),
    "the range glued to the unit": ([HEAD + [(60, 640, "Glucose"), (230, 640, "195 mg/dL(70-99)")] + table_at(BLOOD, 600)],
                                    {"Glucose": "check", "Sodium": "ok"}, "holds a normal range"),
    "a remark behind the range": ([HEAD + [(60, 640, "Calcium"), (230, 640, "9.4"), (320, 640, "mg/dL"), (400, 640, "8.5-10.5"), (500, 640, "HEM")] + table_at(BLOOD, 600)],
                                  {"Calcium": "check", "Sodium": "ok"}, "not understood: HEM"),
    "sentences": ([HEAD + table_at(BLOOD) + [(60, 520, "A fasting glucose of 126 mg/dL"), (60, 500, "Cutoff 50 ng/mL"), (60, 480, "Last result 101 mg/dL 70-99")]],
                  {"A fasting glucose of": "check", "Cutoff": "check", "Last result": "check", "Sodium": "ok"}, "explanation")}


@mac
@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_line_is_read_only_if_the_layout_is_understood(data_dir, tmp_path, layout):
    pages, expected, reason = LAYOUTS[layout]
    draft = labreport.read(drawn(tmp_path / "r.pdf", *pages))
    status = {line["name"]: line["status"] for line in draft["lines"]}
    assert {name: status.get(name) for name in expected} == expected
    assert all(reason in " ".join(line["why"]) for line in draft["lines"] if expected.get(line["name"]) == "check")
    assert draft["date"] == (None if "two days" in layout else "2025-03-14")


@pytest.mark.parametrize("text", ["URINALYSIS", "Urinalysis, Complete", "Diagnosis: Urinary tract infection", "Specimens received: Blood, Urine", "UA", "HARNSTATUS", "Stuhl",
                                  "BAL FLUID", "24-HOUR COLLECTION", "Ordered Items: CBC; Lipid Panel; Urinalysis, Routine"])
def test_below_any_word_about_another_specimen_the_user_says_what_a_result_is_from(report, text):
    """Where such a section begins and ends can't be read for sure: "CHEMISTRY" can be a part of it or its end."""
    report.read["pages"] = [page([("Sodium", "140", "mmol/L", "135-145"), (text, "", "", ""), ("Creatinine", "120", "mg/dL", "20-275"),
                                  ("CHEMISTRY", "", "", ""), ("Glucose", "15", "mg/dL", "0-15"), ("TUMOR MARKERS", "", "", ""), ("PSA", "1.2", "ng/mL", "0-4")]),
                            {**page([("Chloride", "101", "mmol/L", "98-107")]), "page": 2}]
    answer = report()
    lines, ref = by_name(answer), answer["ref"]
    asked = ["Creatinine", "Glucose", "PSA", "Chloride"]
    assert lines["Sodium"]["status"] == ("check" if len(text.split()) > 5 else "ok")  # a long row can also say something about the line above
    assert [lines[n]["status"] for n in asked] == ["check"] * 4 and "specimen" in answer["instruction"]
    numbers = {n: lines[n]["line"] for n in asked}
    assert "blood, urine or something else" in report(ref=ref, confirm=True, checked=[numbers["Glucose"]])["error"] and stored() == {}
    assert "specimen must be one of" in report(ref=ref, fixes=[{"line": numbers["Glucose"], "specimen": "wood"}])["error"]
    told = [{"line": numbers[n], "specimen": "blood" if n in ("PSA", "Chloride") else "random urine"} for n in asked]
    fixed = by_name(report(ref=ref, fixes=told))
    assert fixed["Creatinine"]["specimen"] == "Urine" and "specimen" not in fixed["PSA"]
    report(ref=ref, confirm=True, checked=list(numbers.values()))
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(id="h9", code={"text": "Creatinine"}, valueQuantity={"value": 0.9, "unit": "mg/dL"}), None)
        assert [p["value"] for p in fhir.observation_series(vault, "Creatinine")["points"]] == [0.9]
        assert [p["value"] for p in fhir.observation_series(vault, "PSA")["points"]] == [1.2]


def test_what_the_agent_read_below_a_heading_is_asked_too(report):
    rows = [{"page": 1, "name": n, "value": v, "unit": u, "range": r} for n, v, u, r in BLOOD]
    lines, _ = labreport.merge([page(BLOOD, how="picture")], [*rows, {"name": "Creatinine", "value": "120", "unit": "mg/dL", "specimen": "urine"}])
    status = {x["name"]: x for x in lines}
    assert status["Sodium"]["status"] == "ok" and status["Creatinine"]["specimen"] == "Urine" and labreport.asks_specimen(status["Creatinine"])
    lines, _ = labreport.merge([page([*BLOOD, ("URINALYSIS", "", "", "")], how="picture")], [*rows, {"name": "Creatinine", "value": "120", "unit": "mg/dL"}])
    assert [labreport.asks_specimen(x) for x in lines if x["name"] == "Creatinine"] == [True]  # the Mac saw the heading, the agent the result


def test_letters_for_a_damaged_sample_are_asked_about_also_on_every_line():
    lines, _ = labreport.merge([page([(n, v, u, f"{r} HEM") for n, v, u, r in BLOOD])])
    assert {x["status"] for x in lines} == {"check"}
    assert {x["status"] for x in labreport.merge([page([(n, v, u, f"{r} EN") for n, v, u, r in BLOOD])])[0]} == {"ok"}


@pytest.mark.parametrize("names, people", [
    (("Patient: Jane Example", "Patient Name: EXAMPLE, JANE", "Name: Jane Marie Example"), 1), (("Patient: Jane Example", "Physician Name: Dr Sample"), 1),
    (("Facility Name: Example Lab",), 0), (("Patient: Jane Example", "Patient: John Sample"), 2)])
def test_one_person_written_in_several_ways_is_one(names, people):
    assert labreport.report_people([page(TABLE, collected=name) for name in names]) == people


def test_days_that_can_be_read_in_two_ways_still_count_as_days():
    two = [page(TABLE, collected=f"Collected: {day}") for day in ("03/04/2025", "05/06/2025")]
    assert labreport.report_days(two) == {"03/04/2025", "05/06/2025"} and labreport.report_date(two) is None
    for same in ("03/04/2025", "March 4, 2025"), ("03/14/2025", "03/14/25"):
        assert labreport.report_date([page(TABLE, collected=f"Collected: {day}") for day in same]) in ("2025-03-04", "2025-03-14")


EARLIER = {
    "two dates in the header": [("", "03/14/2025", "01/05/2024", "Range")], "previous above result": [("", "", "Previous", ""), ("Test", "Result", "Result", "Range")],
    "test name and previous": [("Test Name", "Current", "Previous", "Range")], "two reports": [("", "Current Report", "Previous Report", "")],
    "test name above two days": [("Test Name", "Result", "Result", ""), ("", "03/14/2025", "01/05/2024", "")], "a row with two values": [("Magnesium", "2.0", "1.9", "1.6-2.6")], "baseline": [("Test", "Result", "Baseline", "Range")], "a second result": [("Test", "Result 1", "Result 2", "Range")]}


@pytest.mark.parametrize("header", EARLIER)
def test_a_page_with_earlier_results_is_asked_about(header):
    lines, _ = labreport.merge([page([*EARLIER[header], *BLOOD]), {**page([("Calcium", "9.4", "mg/dL", "8.5-10.5")]), "page": 2}])
    assert {x["status"] for x in lines} == {"check"} and all("earlier results" in " ".join(x["why"]) for x in lines) and len(lines) == 4


ORDINARY = {
    "birth and receipt in one row": [("DOB: 01/02/1980", "", "Received: 03/15/2025", "")], "receipt and report": [("Received: 03/15/2025", "", "Reported: 03/16/2025", "")],
    "days below their labels": [("Collected", "Received", "Reported", ""), ("03/14/2025", "03/15/2025", "03/16/2025", "")],
    "account and age": [("Account Number", "12345678", "Age", "45")], "last name": [("Last Name: EXAMPLE", "", "", "")],
    "low and high": [("Test", "Result", "Low", "High")], "a sentence": [("This test was not performed before 2020; see history.", "", "", "")],
    "advice": [("No strenuous exercise 24 hours before the draw", "", "", ""), ("Report is void if altered", "", "", ""), ("Drink fluid before the draw", "", "", "")]}


@pytest.mark.parametrize("header", ORDINARY)
def test_the_header_of_an_ordinary_report_costs_no_question(header):
    lines, _ = labreport.merge([page([*ORDINARY[header], *BLOOD])])
    why = {x["name"]: [w for w in x["why"] if labreport.BESIDE not in w and labreport.ABOUT_IT not in w] for x in lines}  # a short row right above can still be half a name
    assert why == {n: [] for n, *_ in BLOOD} and (header == "advice" or {x["status"] for x in lines} == {"ok"})


def test_order_numbers_and_laboratory_codes_are_no_second_value():
    pieces = [[t, x, 0.2 + 0.04 * i, 0.02, 0] for i, (n, v, u, r) in enumerate(BLOOD) for x, t in zip((0.05, 0.3, 0.35, 0.5, 0.7, 0.9), (n, "01", v, u, r, "4711"))]
    lines = [labreport._line_of(row, "picture") for row in labreport.visual_rows({"how": "picture", "lines": pieces})]
    assert not labreport._lists_earlier(labreport.visual_rows({"how": "picture", "lines": pieces}), lines)


@pytest.mark.parametrize("value", ["120", "121"])
def test_a_heading_that_only_the_agent_saw_is_asked_about(value):
    seen = [{"name": "Creatinine", "value": value, "unit": "mg/dL", "range": "20-275", "specimen": "urine"}]
    [line] = labreport.merge([page([("Creatinine", "120", "mg/dL", "20-275")], how="picture")], seen)[0]
    assert line["specimen"] == "Urine" and line["status"] == "check" and labreport.asks_specimen(line)


def rows_at(*rows):
    """Rows as the PDF's text gives them: (text, left, row number)."""
    return {"page": 1, "how": "text", "lines": [[t, x, 0.1 + 0.03 * n, 0.02, 0] for t, x, n in rows]}


HALVES = {
    "direct below bilirubin": ([("Sodium 140 mmol/L 135-145", .1, 0), ("Bilirubin 0.2 mg/dL 0.0-0.3", .1, 1), ("Direct", .1, 2)], ["ok", "check"]),
    "the same with an indent": ([("Sodium 140 mmol/L 135-145", .1, 0), ("Bilirubin 0.2 mg/dL 0.0-0.3", .1, 1), ("Direct", .14, 2)], ["ok", "check"]),
    "a group above its parts": ([("Sodium 140 mmol/L 135-145", .1, 0), ("Testosterone", .1, 1), ("Total 500 ng/dL 250-1100", .14, 2), ("Free 9.1 ng/dL 4.6-22.4", .14, 3)], ["check"] * 3),
    "a panel ends it": ([("Testosterone", .1, 0), ("Free 9.1 ng/dL 4.6-22.4", .14, 1), ("LIPID PANEL", .1, 2), ("HDL Cholesterol 55 mg/dL >40", .1, 3)], ["check", "ok"]),
    "a remark below": ([("Sodium 140 mmol/L 135-145", .1, 0), ("Potassium 6.9 H mmol/L 3.5-5.1", .1, 1), ("Specimen grossly hemolyzed. Result may be falsely elevated.", .1, 2)], ["ok", "check"]),
    "an unknown heading": ([("Sodium 140 mmol/L 135-145", .1, 0), ("WELLNESS SCREEN PLUS", .1, 1), ("Calcium 9.4 mg/dL 8.5-10.5", .1, 2)], ["check", "check"]),
    "visits as columns": ([("Visit 1 Visit 2", .4, 0), ("Sodium 140 mmol/L 135-145", .1, 1), ("Calcium 9.4 mg/dL 8.5-10.5", .1, 2)], ["check", "check"]),
    "months as columns": ([("Mar 2025 Jan 2024", .4, 0), ("Sodium 140 mmol/L 135-145", .1, 1)], ["check"]),
    "a plain header": ([("Test Result Units Reference Range", .1, 0), ("Sodium 140 mmol/L 135-145", .1, 1)], ["ok"]),
    "a header that looks like a result": ([("Test Result Result 2 Units Range", .1, 0), ("Sodium 140 mmol/L 135-145", .1, 1)], ["check"]),
    "the header of a patient portal": ([("Component Your Value Standard Range", .1, 0), ("Sodium 140 mmol/L 135-145", .1, 1)], ["ok"]),
    "panels as one laboratory writes them": ([("LIPID PANEL, STANDARD", .1, 0), ("HDL Cholesterol 55 mg/dL >40", .1, 1), ("CBC (INCLUDES DIFF/PLT)", .1, 2),
                                              ("Hemoglobin 14.1 g/dL 13.2-17.1", .1, 3)], ["ok", "ok"]),
    "a heading that repeats the test": ([("TSH", .1, 0), ("TSH 1.9 mIU/L 0.40-4.50", .1, 1), ("Hemoglobin A1c", .1, 2), ("Hemoglobin A1c 5.4 % <5.7", .1, 3)], ["ok", "ok"]),
    **{f"letterhead: {text}": ([(text, .1, 0), ("Sodium 140 mmol/L 135-145", .1, 4), ("Potassium 4.4 mmol/L 3.5-5.1", .1, 5), ("Calcium 9.4 mg/dL 8.5-10.5", .1, 6)],
                                ["ok"] * 3) for text in (
        "Lab Reference ID: 12345678 Report Status: Final", "Report Status: Final Lab: Example", "Status: Final result", "Your test results are in",
        "Reference Lab: Example Laboratories", "Department of Laboratory Medicine, Example Hospital in Springfield")},
    "a long header further up": ([("Test Visit 1 Visit 2 Units Reference Range", .1, 0), ("Vitamin D 22 ng/mL 30-100", .1, 4), ("Ferritin 45 ng/mL 30-400", .1, 5),
                                    ("Calcium 9.4 mg/dL 8.5-10.5", .1, 6)], ["check"] * 3),
    "a long header with visits": ([("Test Visit 1 Visit 2 Units Reference Range", .1, 0), ("Vitamin D 22 ng/mL 30-100", .1, 1), ("Ferritin 45 ng/mL 30-400", .1, 2)], ["check", "check"]),
    "a long header with months": ([("Test Mar 2025 Jan 2024 Units Reference Range", .1, 0), ("Vitamin D 22 ng/mL 30-100", .1, 1)], ["check"]),
    "a long header with today": ([("Test Today 6 months ago Units Reference Range", .1, 0), ("Vitamin D 22 ng/mL 30-100", .1, 1)], ["check"]),
    "a group above the column titles": ([("BILIRUBIN FRACTIONS", .1, 0), ("Test Result Flag Units Range", .1, 1), ("Conjugated 0.2 mg/dL 0.0-0.3", .1, 2),
                                         ("Unconjugated 0.6 mg/dL 0.2-0.8", .1, 3)], ["check", "check"]),
    "column titles below a group further down": ([("Sodium 140 mmol/L 135-145", .1, 0), ("BILIRUBIN FRACTIONS", .1, 1), ("Test Result Flag Units Range", .1, 2),
                                                  ("Conjugated 0.2 mg/dL 0.0-0.3", .1, 3)], ["check", "check"]),
    "a panel above the column titles": ([("LIPID PANEL", .1, 0), ("Test Result Flag Units Range", .1, 1), ("HDL Cholesterol 55 mg/dL >40", .1, 2)], ["ok"]),
    "a part of a name on its own": ([("Free 9.1 ng/dL 4.6-22.4", .1, 0), ("Total 500 ng/dL 250-1100", .1, 1), ("Total Cholesterol 180 mg/dL <200", .1, 2)], ["check", "check", "ok"]),
    "a footer further down": ([("Sodium 140 mmol/L 135-145", .1, 0), ("Potassium 4.4 mmol/L 3.5-5.1", .1, 1), ("Questions? Call the laboratory", .1, 6)], ["ok", "ok"])}


@pytest.mark.parametrize("rows", HALVES)
def test_only_known_harmless_rows_stand_between_results_without_a_question(rows):
    given, status = HALVES[rows]
    lines, _ = labreport.merge([rows_at(*given)])
    assert [x["status"] for x in lines] == status, [x["why"] for x in lines]


def test_a_second_table_that_the_picture_gives_as_one_piece_is_seen():
    pieces = lambda *cells: [[t, x, y, 0.02, 0, x + 0.012 * len(t)] for t, x, y in cells]
    page_ = {"page": 1, "how": "picture", "lines": pieces(("Triglycerides", 0.1, 0.1), ("Sodium 140 mmol/L 135-145", 0.32, 0.1),
                                                          ("HDL", 0.1, 0.14), ("Chloride 101 mmol/L 98-107", 0.32, 0.14))}
    rows = labreport.visual_rows(page_)
    against = labreport._columns(rows, [labreport.parse_line(row["text"]) for row in rows])
    assert all(any("far apart" in why for why in reasons) for reasons in against)


def test_the_reply_never_quotes_a_row_that_can_hold_a_name(report):
    report.read["pages"] = [page([("Sodium", "140", "mmol/L", "135-145"), ("Jane Example 01/02/1980 Specimen: Urine", "", "", ""), ("Glucose", "15", "mg/dL", "0-15"),
                                  ("Jane Example hemolyzed", "", "", ""), ("Protein", "12", "mg/dL", "0-15")])]
    answer = report()
    assert "Jane" not in json.dumps(answer) and "urine" in " ".join(by_name(answer)["Glucose"]["why"])


def test_the_check_page_shows_every_page_in_full_unless_something_on_it_is_hidden(report, monkeypatch, tmp_path):
    monkeypatch.setattr(labreport, "_size", lambda path: (850, 1100))
    for n in (1, 2, 3):
        (tmp_path / f"page-{n}.png").write_bytes(b"picture")
    line = lambda n, on, **more: {"line": n, "page": on, "name": f"Test {n}", "value": "1", "status": "ok", "why": [], "top": 0.2, "bottom": 0.22, **more}
    draft = {"lines": [line(1, 1), line(2, 1), line(3, 2), line(4, 2, hidden=True), line(5, 3)], "unread": [{"page": 3, "text": "secret", "hidden": True}],
             "saved": [], "file": "report.pdf", "date": "2025-03-14", "private_pages": [2, 3],
             "pages": [[1, "text"], [2, "text"], [3, "text"], [4, "picture"]]}
    (tmp_path / "page-4.png").write_bytes(b"picture")
    text = labreport.page_html(draft, tmp_path)
    assert text.count("class='whole'") == 2 and "<img class='whole' src='page-1.png'" in text and "<img class='whole' src='page-4.png'" in text
    assert text.count("No result was read on this page.") == 1 and text.index("Page 4 of the report") < text.index("No result was read")
    assert text.count("isn't shown in full") == 2 and "secret" not in text and "Test 4" not in text
    assert text.index("Page 1 of the report") < text.index("Test 1") < text.index("Test 2") < text.index("Test 3")


PRIVATE = {"above": ([("Diagnosis: major depression", 60, 700)], "text"), "below": ([("Comment: BRCA1 mutation found, see separate letter.", 60, 200)], "text"),
           "a heading": ([("BRCA1 GENE PANEL", 60, 400), ("Result follows by mail", 60, 380)], "text"),
           "over two rows": ([("Comment: family history of breast", 60, 200), ("cancer, see letter", 60, 180)], "text"), "nothing": ([("Example Laboratory", 60, 700)], "text"),
           "only in the picture": ([], "text"), "a photo": ([], "picture")}


@pytest.mark.parametrize("where", PRIVATE)
def test_a_page_with_a_hidden_subject_in_any_row_is_not_shown_in_full(report, monkeypatch, where):
    given, how = PRIVATE[where]
    read = page(TABLE, how=how)
    read["lines"] += [[text, 0.1, 1 - y / 792, 0.02, 0] for text, x, y in given]
    if where == "only in the picture":
        read["seen"].append(["Diagnosis: major depression", 0.1, 0.9, 0.02, 0])
    report.read["pages"] = [read]
    look = lambda answer: labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    in_full = lambda text: "There is no picture of this page" in text or "class='whole'" in text  # the made-up reading has no picture file
    report.ctx.config["lab_reports"] = "mac"
    answer = report()
    assert in_full(look(answer))
    report.ctx.config["hidden_categories"] = ["cancer_risk", "mental_health"]  # also when hidden later
    again = report(ref=answer["ref"])
    assert in_full(look(again)) == (where == "nothing")
    assert "depression" not in json.dumps(again) + look(again) and "BRCA1" not in json.dumps(again) + look(again)


def test_two_chats_that_read_the_same_report_wait_for_each_other(report, monkeypatch):
    inside, met, slow = [], [], labreport.read_on_mac

    def read(*args):
        inside.append(1)
        met.append(len(inside))
        time.sleep(0.05)
        inside.pop()
        return slow(*args)
    monkeypatch.setattr(labreport, "read_on_mac", read)
    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(lambda _: report(), range(4)))
    assert not any("error" in a for a in answers) and len({a["ref"] for a in answers}) == 1 and max(met) == 1


def test_erase_waits_until_a_report_is_read(report, monkeypatch):
    seen, slow = [], labreport.read_on_mac

    def read(*args):
        with jobs.erasing() as free:
            seen.append(free)
        return slow(*args)
    monkeypatch.setattr(labreport, "read_on_mac", read)
    assert "error" not in report() and seen == [False]
    with jobs.erasing() as free:
        assert free


def test_a_page_with_a_hidden_line_is_private_whatever_hid_it(report):
    ref = report()["ref"].split(":")[1]
    draft, hiding = labreport.load(ref), Policy(hidden=frozenset({Category.CANCER_RISK}))
    assert labreport.private_pages(hiding, draft) == []
    draft["lines"][0]["hidden"] = True
    assert labreport.private_pages(hiding, draft) == [1]


ONLY_SEEN = {"a remark": (("Specimen hemolyzed",), None, ["ok", "check", "check"], [False] * 3),
             "a heading of another specimen": (("URINALYSIS",), None, ["ok", "check", "check"], [False, True, True]),
             "another heading at the same height": (("URINALYSIS",), ("LIPID PANEL",), ["ok", "check", "check"], [False, True, True]),
             "beside a result in the text": (("Potassium", "4.4", "mmol/L", "3.5-5.1 URINALYSIS"),) * 2 + (["ok", "check", "check"], [False, True, True]),
             "beside a result, only in the picture": (("Potassium", "4.4", "mmol/L", "3.5-5.1 URINALYSIS"), ("Potassium", "4.4", "mmol/L", "3.5-5.1"), ["ok", "check", "check"], [False, True, True]),
             "beside a result, only in the text": (("Potassium", "4.4", "mmol/L", "3.5-5.1"), ("Potassium", "4.4", "mmol/L", "3.5-5.1 URINALYSIS"), ["ok", "check", "check"], [False, True, True]),
             "a misread unit": (("Potassium", "4.4", "UA", "3.5-5.1"), ("Potassium", "4.4", "U/L", "3.5-5.1"), ["ok"] * 3, [False] * 3),
             "UA in the name": (("Potassium UA", "44", "mmol/L", "25-125"),) * 2 + (["ok", "check", "check"], [False, True, True]),
             "a harmless heading": (("LIPID PANEL",), None, ["ok"] * 3, [False] * 3)}


@pytest.mark.parametrize("what", ONLY_SEEN)
def test_a_row_that_only_the_picture_shows_counts_as_well(what):
    """A scan's invisible text layer can lack a row, or say something else there."""
    shown, layer, status, asks = ONLY_SEEN[what]
    results = [("Sodium", "140", "mmol/L", "135-145"), ("Chloride", "101", "mmol/L", "98-107"), ("Calcium", "9.4", "mg/dL", "8.5-10.5")]
    seen = [results[0], shown, *results[1:]]
    read = page([results[0], layer or ("",), *results[1:]], seen=seen)
    lines, _ = labreport.merge([read])
    beside = [x for x in lines if x["name"].startswith("Potassium")]
    assert len(beside) == (shown[0].startswith("Potassium"))
    assert all(labreport.asks_specimen(x) == (asks[1] or asks[2]) and x["status"] == status[1] for x in beside), [x["why"] for x in beside]
    lines = [x for x in lines if x not in beside]
    assert [labreport.asks_specimen(x) for x in lines] == asks
    assert [x["status"] for x in lines][1:] == status[1:], [x["why"] for x in lines]


def test_a_corrected_word_loses_the_doubt_about_the_old_one(report):
    report.read["pages"] = [page([("Hepatitis C Antibody", "Reactive", "", "Non-Reactive"), ("Sodium", "140", "mmol/L", "135-145")])]
    answer = report()
    about = [w for w in by_name(answer)["Hepatitis C Antibody"]["why"] if "second half" in w]
    fix = lambda value: by_name(report(ref=answer["ref"], fixes=[{"line": 1, "value": value}]))["Hepatitis C Antibody"]["why"]
    same = fix("Reactive")
    assert about and all(w in same for w in about)
    assert not any(w in fix("Negative") for w in about)


MEANINGS = {  # printed value, unit, range, the sign before the decimals, and what has to be stored: value, low, high
    "a point for thousands": ("250.000", "/uL", "150.000-400.000", ",", 250000, 150000, 400000),
    "a point for decimals": ("6.500", "/uL", "4.000-10.000", ".", 6.5, 4, 10),
    "a comma for decimals": ("1,250", "mIU/L", "0,450-4,500", ",", 1.25, 0.45, 4.5),
    "a comma for thousands": ("5,250", "/uL", "4,000-10,000", ".", 5250, 4000, 10000),
    "both signs": ("1.234,5", "ng/mL", "30,0-2.000,0", ",", 1234.5, 30, 2000),
    "both signs the other way": ("1,234.5", "ng/mL", "30.0-2,000.0", ".", 1234.5, 30, 2000),
    "twice": ("1.234.567", "/uL", "150.000-4.000.000", ",", 1234567, 150000, 4000000),
    "a range that can't be read before": ("1.250", "mg/dL", "700,0-1.600,0", ",", 1250, 700, 1600),
    "no unit, but a whole number of 100 or more": ("1.271", "", "573-2.614", ",", 1271, 573, 2614),
    "only the range": ("250", "/uL", "150,000-400,000", ",", 250, 150, 400)}


@pytest.mark.parametrize("what", MEANINGS)
def test_a_number_that_can_mean_two_things_is_saved_only_with_its_meaning(report, what):
    """"250.000" was compared with the paper and is right, and still 250 was stored instead of 250000."""
    value, unit, range_, sign, stored_as, low, high = MEANINGS[what]
    report.read["pages"] = [page([("Sodium", "140", "mmol/L", "135-145"), ("Result X", value, unit, range_)])]
    answer = report()
    line = next(x["line"] for x in answer["lines"] if x["name"] == "Result X")
    assert "decimal_sign" in answer["instruction"] and by_name(answer)["Result X"]["status"] == "check"
    assert "decimal_sign" in report(ref=answer["ref"], confirm=True, checked=[line])["error"] and stored() == {}
    now = by_name(report(ref=answer["ref"], decimal_sign=sign))["Result X"]
    assert float(now["value"]) == stored_as and labreport.limits(now["range"]) == {"low": low, "high": high}  # the user sees what is stored
    saved = report(ref=answer["ref"], confirm=True, checked=[line])
    row = stored()["Result X"]
    assert saved["saved"] and (row["value_num"], row["ref_low"], row["ref_high"]) == (stored_as, low, high)


def test_an_answer_that_does_not_fit_a_number_changes_nothing(report):
    """"5.4" misread as "5,4" in a report with a decimal point is not 54."""
    report.read["pages"] = [page([("Potassium", "5,4", "mmol/L", "3.5-5.1"), ("TSH", "0,450", "mIU/L", "0.3-4.5"), ("Platelets", "250,000", "/uL", "150,000-400,000")])]
    answer = report()
    now = by_name(report(ref=answer["ref"], decimal_sign="."))
    assert [now[n]["value"] for n in ("Potassium", "TSH", "Platelets")] == ["5,4", "0,450", "250000"]
    lines = {n: now[n]["line"] for n in now}
    assert "doesn't fit" in report(ref=answer["ref"], confirm=True, checked=[lines["Potassium"]])["error"]
    fixed = by_name(report(ref=answer["ref"], fixes=[{"line": lines["Potassium"], "value": "5.4", "flag": "High"}, {"line": lines["TSH"], "value": "0.450"}]))
    assert not any(why in (labreport.POINT, labreport.COMMA) for x in fixed.values() for why in x.get("why", ()))
    report(ref=answer["ref"], confirm=True, checked=list(lines.values()))
    assert {n: r["value_num"] for n, r in stored().items()} == {"Potassium": 5.4, "TSH": 0.45, "Platelets": 250000}


GERMAN = [("Platelets", "250.000", "/uL", "150.000-400.000"), ("Cholinesterase", "7.250", "U/L", "5.320-12.920"), ("Immunoglobulin G", "1.250", "mg/dL", "700-1.600"),
          ("NT-proBNP", "1.250", "pg/mL", "<1.800"), ("D-Dimer", "980", "ng/mL", "<1.000"), ("Potassium", "4,5", "mmol/L", "3,5-5,1"), ("TSH", "1,250", "mIU/L", "0,450-4,500")]


def numbers_of(report, ref, **more):
    return {x["name"]: (float(x["value"]), labreport.limits(x["range"])) for x in report(ref=ref, **more)["lines"]}


def test_one_answer_counts_for_every_line_and_a_second_one_replaces_it(report):
    report.read["pages"] = [page(GERMAN)]
    answer = report()
    assert all(x["status"] == "check" for x in answer["lines"])  # none of them is clear
    comma = {"Platelets": (250000, {"low": 150000, "high": 400000}), "Cholinesterase": (7250, {"low": 5320, "high": 12920}), "Immunoglobulin G": (1250, {"low": 700, "high": 1600}),
             "NT-proBNP": (1250, {"high": 1800}), "D-Dimer": (980, {"high": 1000}), "Potassium": (4.5, {"low": 3.5, "high": 5.1}), "TSH": (1.25, {"low": 0.45, "high": 4.5})}
    assert numbers_of(report, answer["ref"], decimal_sign=",") == comma
    assert by_name(report(ref=answer["ref"]))["TSH"]["value"] == "1.25"  # "1.250" would look like 1250 again
    point = by_name(report(ref=answer["ref"], decimal_sign="."))
    assert point["Platelets"]["value"] == "250.000" and labreport.MISFIT in point["Potassium"]["why"]  # "4,5" can't be thousands
    assert numbers_of(report, answer["ref"], decimal_sign=",") == comma == numbers_of(report, answer["ref"])  # the first answer leaves no trace
    report(ref=answer["ref"], confirm=True, checked=[x["line"] for x in answer["lines"]])
    assert {n: r["value_num"] for n, r in stored().items()} == {n: v for n, (v, _) in comma.items()}


def test_a_count_without_a_unit_waits_for_the_answer_and_a_density_keeps_its_point(report):
    report.read["pages"] = [page([*GERMAN[:1], ("Leukocytes", "6.500", "", "4.000-9.000"), ("Specific Gravity", "1.015", "", "1.005-1.030"), ("Sodium", "140", "mmol/L", "135-145")])]
    answer = report()
    line = {x["name"]: x["line"] for x in answer["lines"]}
    assert "decimal_sign" in report(ref=answer["ref"], confirm=True, checked=[line["Leukocytes"]])["error"] and stored() == {}
    report(ref=answer["ref"], confirm=True)  # without an answer only the clear line is saved
    assert set(stored()) == {"Sodium"}
    now = numbers_of(report, answer["ref"], decimal_sign=",")
    assert now["Leukocytes"] == (6500, {"low": 4000, "high": 9000}) and now["Specific Gravity"] == (1.015, {"low": 1.005, "high": 1.03})


def test_a_line_that_looked_clear_and_is_changed_by_the_answer_is_marked(report):
    report.read["pages"] = [page([*GERMAN[:1], ("INR", "1.100", "", "<1.200"), ("Sodium", "140", "mmol/L", "135-145")])]
    ref = report()["ref"]
    now = by_name(report(ref=ref, decimal_sign=","))
    assert labreport.CHANGED in now["INR"]["why"] and now["INR"]["status"] == "check" and now["Sodium"]["status"] == "ok"
    report(ref=ref, confirm=True)
    assert set(stored()) == {"Platelets", "Sodium"}
    back = by_name(report(ref=ref, decimal_sign="."))["INR"]
    assert back["value"] == "1.100" and labreport.CHANGED not in back.get("why", ())


def test_a_correction_after_the_answer_never_mixes_two_ways_of_writing(report):
    report.read["pages"] = [page([("D-Dimer", "1,250", "mg/L", "<1,500"), ("Sodium", "140", "mmol/L", "135-145")])]
    ref = report()["ref"]
    assert numbers_of(report, ref, decimal_sign=",")["D-Dimer"] == (1.25, {"high": 1.5})
    assert numbers_of(report, ref, fixes=[{"line": 1, "range": "0,100-1,500"}], decimal_sign=",")["D-Dimer"] == (1.25, {"low": 0.1, "high": 1.5})
    assert numbers_of(report, ref, fixes=[{"line": 1, "value": "1,350"}])["D-Dimer"] == (1.35, {"low": 0.1, "high": 1.5})
    odd = by_name(report(ref=ref, fixes=[{"line": 1, "value": "1.4"}]))["D-Dimer"]
    assert labreport.MISFIT in odd["why"] and "doesn't fit" in report(ref=ref, confirm=True, checked=[1])["error"] and stored() == {}
    assert "must be" in report(ref=ref, decimal_sign=";")["error"]


def test_the_answer_needs_lines_the_user_has_seen(report):
    report.read["pages"] = [page(GERMAN)]
    assert "has to see the lines first" in report(decimal_sign=".")["error"]


def test_a_saved_number_follows_a_second_answer(report):
    report.read["pages"] = [page(GERMAN[:1])]
    ref = report()["ref"]
    report(ref=ref, decimal_sign=".")
    report(ref=ref, confirm=True, checked=[1])
    assert stored()["Platelets"]["value_num"] == 250
    changed = report(ref=ref, decimal_sign=",")
    line = by_name(changed)["Platelets"]
    assert "already_saved" not in changed and (line["value"], line["printed"], changed["decimal_sign"]) == ("250000", "250.000", ",")
    report(ref=ref, confirm=True, checked=[1])
    assert {n: r["value_num"] for n, r in stored().items()} == {"Platelets": 250000}


@pytest.mark.parametrize("row", ["Specific Gravity 1.015 1.005-1.030", "pH 7.350 7.350-7.450", "INR 1.012 0.9-1.1", "TSH 1.230 mIU/L 0.450-4.500", "Creatinine 1.015 mg/dL 0.76-1.27",
                                 "Troponin 0.012 ng/mL <0.040", "Potassium 4.4 mmol/L 3.5-5.1", "Free T4 1.250 ng/dL 0.82-1.77"])
def test_a_line_that_shows_its_decimal_point_itself_is_not_asked_about(row):
    assert not labreport.asks_decimal({"why": labreport.doubts(labreport.parse_line(row))})


def test_another_spelling_of_the_same_word_is_no_correction():
    line = {"name": "Rubella", "value": "Non Reactive", "unit": None, "range": None, "flag": None, "why": ["this may be the normal range, not the result"], "status": "check"}
    for value, stays in (("Non-Reactive", True), ("non reactive", True), ("Reactive", False)):
        now = {**line, "why": list(line["why"])}
        labreport.correct(now, {**{k: line[k] for k in ("name", "unit", "flag")}, "value": value, "range": "Non-Reactive"}, True)
        assert (line["why"][0] in now["why"]) == stays, value  # "yes, that is the normal range" doesn't make it a result


def test_a_result_that_names_urine_starts_the_question_for_those_below():
    lines, _ = labreport.merge([page([("Sodium", "140", "mmol/L", "135-145"), ("Urine Sodium", "80", "mmol/L", "40-220"), ("Glucose", "15", "mg/dL", "0-15")])])
    assert [labreport.asks_specimen(x) for x in lines] == [False, True, True]


@pytest.mark.parametrize("said, stored_as", [("random urine", "Urine"), ("blood", None), ("capillary", None), ("bone marrow", "Other body fluid or tissue"), ("other", "Other body fluid or tissue"),
                                             ("not urine, blood", "one of"), ("wood", "one of")])
def test_the_answer_names_one_specimen(said, stored_as):
    if stored_as == "one of":
        with pytest.raises(labreport.ReportError, match="one of"):
            labreport.specimen_of(said)
    else:
        assert labreport.specimen_of(said) == stored_as


@mac
def test_a_scan_with_a_stamp_is_a_picture_and_a_row_only_in_the_picture_is_named(data_dir, tmp_path):
    page_ = labreport.read_on_mac(drawn(tmp_path / "r.pdf", HEAD + table_at(BLOOD)), tmp_path)["pages"][0]
    stamp = {**page_, "lines": [["Printed from the patient portal of Example", 0.1, 0.98, 0.01, 0]]}
    assert labreport.read_as(stamp)["how"] == "picture" and labreport.read_as(page_)["how"] == "text"
    short = {**page_, "lines": [piece for piece in page_["lines"] if "Chloride" not in piece[0]]}
    lines, unread = labreport.merge([short])
    assert "Chloride" not in {line["name"] for line in lines} and ["Chloride" in row["text"] for row in unread] == [True]


# ---------------------------------------------------------------- the two readers

def test_a_pdf_with_text_needs_no_second_reader(report):
    answer = report()
    assert {n: line["status"] for n, line in by_name(answer).items()} == dict.fromkeys([r[0] for r in TABLE], "ok")
    assert answer["date"] == "2025-03-14" and stored() == {}


def test_a_hidden_text_layer_that_says_something_else_is_marked(report):
    report.read["pages"] = [page(TABLE, seen=[("Glucose", "101 H", "mg/dL", "70 - 99"), *TABLE[1:]])]
    lines = by_name(report())
    assert lines["Glucose"]["status"] == "check" and "picture differ" in lines["Glucose"]["why"][0]
    assert lines["Potassium"]["status"] == "ok"


@pytest.mark.parametrize("wrong", [("LDL Cholesterol", "107 H", "mg/dL", "70 - 99"), ("Glucose", "70 H", "mg/dL", "70 - 99"), ("Glucose", "107", "mg/dL", "70 - 99"),
                                   ("Glucose", "107 H", "mmol/L", "70 - 99"), ("Glucose", "107 H", "mg/dL", "70 - 990"), ("Glucose", "<107 H", "mg/dL", "70 - 99")])
def test_every_part_of_a_hidden_text_layer_is_compared(report, wrong):
    report.read["pages"] = [page([wrong, *TABLE[1:]], seen=TABLE)]
    assert report()["lines"][0]["status"] == "check"


@pytest.mark.parametrize("text, seen", [("Protein C", "Protein S"), ("LDL", "HDL"), ("ALT", "AST"), ("Free T3", "Free T4"), ("Albumin", "Albumen S"),
                                        ("T3, Free(Direct)", "T4, Free(Direct)"), ("Vitamin B6, Plasma", "Vitamin B8, Plasma"),
                                        ("CD4 Count, Abs", "CD8 Count, Abs"), ("Hepatitis A Ab, IgM", "Hepatitis B Ab, IgM"),
                                        ("Immunoglobulin A, Serum", "Immunoglobulin G, Serum"), ("Cholesterol, HDL Direct", "Cholesterol, LDL Direct"),
                                        ("Creatine", "Creatinine")])
def test_one_letter_can_be_another_test(report, text, seen):
    rest = ("80", "mg/dL", "70 - 99")
    report.read["pages"] = [page([(text, *rest), *TABLE], seen=[(seen, *rest), *TABLE])]
    assert by_name(report())[text]["status"] == "check"


def test_words_of_a_hidden_text_layer_are_compared_whole(report):
    report.read["pages"] = [page([*TABLE, ("HIV Ab", "Reactive", "", "Non-reactive")], seen=[*TABLE, ("HIV Ab", "Non-reactive", "", "Non-reactive")])]
    assert by_name(report())["HIV Ab"]["status"] == "check"


def test_results_that_were_not_understood_are_counted_also_at_the_edges(report):
    report.read["pages"] = [page([("Glucose", "95 101", "mg/dL", "70 - 99"), *TABLE[1:], ("LDL", "SEE NOTE", "mg/dL", "<100")], "picture")]
    report.ctx.config["lab_reports"] = "mac"
    answer = report()
    assert "not understood: 101 mg/dL 70 - 99" in by_name(answer)["Glucose"]["why"]
    assert answer["unread"] == [{"page": 1, "lines": 1}]


def neighbour(answer, name):
    """The row that may belong to this line's name: the reply asks, and only the check page shows its words."""
    assert any("may belong to the name: the user can see it on the check page" in why for why in by_name(answer)[name]["why"])
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    section = next(part for part in text.split("<section")[1:] if f"<b>{name}</b>" in part)
    return re.search(r"may belong to the name: ([^<;]*)", section)[1]


def test_a_wrapped_name_is_asked(report):
    report.read["pages"] = [page([TABLE[0], ("eGFR If Non-African", "", "", ""), ("American", "88", "mL/min/1.73", ">59")])]
    answer = report()
    assert neighbour(answer, "American") == "eGFR If Non-African" and "ask for the full name" in answer["instruction"]
    line = by_name(answer)["American"]["line"]
    fixed = report(ref=answer["ref"], fixes=[{"line": line, "name": "eGFR If Non-African American"}])
    assert by_name(fixed)["eGFR If Non-African American"]["status"] == "ok"


@pytest.mark.parametrize("rows, name, other", [
    ([("VITAMIN D,25-OH,", "", "", ""), ("TOTAL,IA", "33", "ng/mL", "30-100")], "TOTAL,IA", "VITAMIN D,25-OH,"),
    ([("Testosterone", "4.5", "ng/dL", "2.0-9.0"), ("(Free)", "", "", "")], "Testosterone", "(Free)")])
def test_the_other_half_of_a_name_can_hold_a_digit_or_stand_below(report, rows, name, other):
    report.read["pages"] = [page([TABLE[0], *rows, *TABLE[2:]])]
    assert neighbour(report(), name) == other


@pytest.mark.parametrize("again", [False, True])  # True: the agent sends the value along, unchanged
@pytest.mark.parametrize("mode", ["mac", "both"])
def test_a_corrected_name_does_not_vouch_for_a_doubtful_value(report, mode, again):
    """The user only said what the test is called. In both modes something speaks against the number."""
    report.ctx.config["lab_reports"] = mode
    report.read["pages"] = [page([("Testosterone", "", "", ""), ("Free", "1321", "ng/dL", "2.0-9.0")], how="picture")]
    rows = {"rows": [{"page": 1, "name": "Free", "value": "13.21", "unit": "ng/dL", "range": "2.0-9.0"}]} if mode == "both" else {}
    answer = report(**rows)
    extra = {"value": answer["lines"][0]["value"]} if again else {}
    fixed = report(ref=answer["ref"], fixes=[{"line": 1, "name": "Testosterone, Free", **extra}], date="2025-03-14")
    line = fixed["lines"][0]
    assert line["name"] == "Testosterone, Free" and line["status"] == "check" and not any("belong to the name" in w for w in line["why"])
    assert ("other" in line) == (mode == "both")
    assert "no line is ready" in report(ref=answer["ref"], confirm=True)["error"] and not stored()
    report(ref=answer["ref"], confirm=True, checked=[1])
    assert len(stored()) == 1


def test_a_corrected_value_does_not_vouch_for_the_unit_and_the_name(report):
    report.read["pages"] = [page([("Testosterone", "", "", ""), ("Free", "1321", "ng/dL", "2.0-9.0")], how="picture")]
    ref = report(rows=[{"page": 1, "name": "Free", "value": "13.21", "unit": "ng/mL", "range": "2.0-9.0"}])["ref"]
    line = report(ref=ref, fixes=[{"line": 1, "value": "8.21"}])["lines"][0]
    assert line["value"] == "8.21" and line["status"] == "check" and line["other"]["unit"] == "ng/dL"
    assert any("belong to the name" in w for w in line["why"]) and any("two readers differ" in w for w in line["why"])


@pytest.mark.parametrize("row, fix, left", [
    (("Glucose", "1321", "mg/dL", "70 - 99"), {"value": "88"}, []),
    (("Glucose", "1321", "mg/dL", "70 - 99"), {"value": "1321.0"}, ["far outside the printed range"]),
    (("Glucose", "1321", "mg/dL", "70 - 99"), {"unit": "mg/L"}, ["far outside the printed range"]),
    (("Testosterone,", "4.5", "ng/dL", "2.0 - 9.0"), {"name": "Testosterone, Free"}, []),
    (("Glucose", "88", "mgdL", "70 - 99"), {"unit": "mg/dL"}, []),
    (("LDL-C", "<100", "mg/dL", ""), {"range": "<100"}, ["this may be the normal range, not the result"]),
    (("LDL-C", "<100", "mg/dL", ""), {"value": "88", "range": "<100"}, []),
    (("LDL-C", "<100", "mg/dL", ""), {"value": "<100.0", "range": "<100"}, ["this may be the normal range, not the result"]),
    (("Glucose", "1321", "mg/dL", "70 - 99"), {"value": "1421"}, ["far outside the printed range"]),
    (("CK", "1.250", "U/L", "<190"), {"value": "1250"}, ["far outside the printed range"]),
    (("Vitamin D", "3", "<4", "ng/mL"), {"name": "Vitamin D3", "range": "<4", "unit": "ng/mL"}, None),
    (("Glucose", "1321", "mg/dL", "70 - 99"), {"range": "700 - 1990"}, ["far outside the printed range"])])
def test_a_corrected_line_is_judged_anew(report, row, fix, left):
    report.read["pages"] = [page([row, *TABLE[1:]])]
    answer = report()
    assert answer["lines"][0]["status"] == "check"
    line = report(ref=answer["ref"], fixes=[{"line": 1, **fix}])["lines"][0]
    if left is not None:
        assert [w for w in line["why"] if w != "corrected by the user" and "not marked" not in w] == left
    assert line["status"] == ("ok" if left == [] else "check")


def test_an_earlier_yes_does_not_cover_a_doubtful_correction(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    assert report(ref=ref, fixes=[{"line": 3, "value": "42"}])["lines"][2]["status"] == "check"
    for _ in range(2):  # the second call can't slip through either
        assert "line 3 was corrected" in report(ref=ref, confirm=True)["error"] and stored()["Potassium"]["value_num"] == 3.2
    assert report(ref=ref, confirm=True, checked=[3])["saved"] and stored()["Potassium"]["value_num"] == 42
    assert report(ref=ref, confirm=True)["saved"]  # compared once is enough


def test_another_spelling_of_the_name_does_not_answer_the_row_above(report):
    report.read["pages"] = [page([TABLE[0], ("eGFR If Non-African", "", "", ""), ("American", "88", "mL/min/1.73", ">59")])]
    line = report(ref=report()["ref"], fixes=[{"line": 2, "name": "american"}])["lines"][1]
    assert line["status"] == "check" and "belong to the name" in line["why"][0]


def test_a_line_named_twice_in_fixes_is_refused(report):
    ref = report()["ref"]
    answer = report(ref=ref, fixes=[{"line": 1, "value": "101"}, {"line": 1, "name": "Glucose, fasting"}], confirm=True)
    assert "twice" in answer["error"] and not stored()


@pytest.mark.parametrize("first", [[], [{"page": 1, "name": "Zinc", "value": "83", "unit": "ug/dL", "range": "60-120"}]])
def test_the_agent_can_not_read_again_after_it_saw_the_macs_lines(report, first):
    report.read["pages"] = [page([("Zinc", "88", "ug/dL", "60-120")], how="picture")]
    assert report()["needs_rows"] and report()["needs_rows"]  # nothing was shown yet
    seen = report(rows=first)
    assert seen["lines"][0]["status"] == "check" and "read_before" not in seen
    copied = [{"page": 1, "name": "Zinc", "value": "88", "unit": "ug/dL", "range": "60-120"}]
    for more in ({"rows": copied}, {}):
        later = report(**more)
        assert later["read_before"] and later["lines"] == seen["lines"]
    assert "no line is ready" in report(ref=seen["ref"], confirm=True, date="2025-03-14")["error"]
    take_out(report, seen["ref"])
    assert report(rows=copied)["lines"][0]["status"] == "ok"


def test_a_flag_in_words_is_kept_and_an_unknown_one_refused(report):
    ref = report()["ref"]
    line = by_name(report(ref=ref, fixes=[{"line": 1, "flag": "Critical high"}]))["Glucose"]
    assert line["flag"] == "High" and "flag must be" in report(ref=ref, fixes=[{"line": 1, "flag": "purple"}])["error"]


def test_a_negative_number_and_a_titer_are_stored_whole(report):
    report.read["pages"] = [page([("Base Excess", "-2.1", "mmol/L", "-2.5 - 2.5"), ("ANA", "1:40", "titer", "Negative"), ("Protein", "Negative", "mg/dL", "Negative")])]
    report(ref=report()["ref"], confirm=True)
    rows = stored()
    assert rows["Protein"]["value_text"] == "Negative" and rows["Base Excess"]["value_num"] == -2.1 and rows["ANA"]["value_text"] == "1:40 titer"


def test_of_a_picture_the_agent_reads_first_and_does_not_see_the_macs_reading(report):
    report.read["pages"] = [page(TABLE, "picture")]
    first = report()
    assert first["needs_rows"] and first["pictures"][0]["path"].endswith("page-1.png")
    assert "107" not in json.dumps(first) and "check_page" not in first
    second = report(rows=ROWS)
    assert {line["status"] for line in second["lines"]} == {"ok"}


@pytest.mark.parametrize("part, value", [("value", "101"), ("unit", "mmol/L"), ("range", "60 - 99"), ("flag", None)])
def test_any_difference_between_the_readers_is_asked(report, part, value):
    report.read["pages"] = [page(TABLE, "picture")]
    line = by_name(report(rows=[{**ROWS[0], part: value}, *ROWS[1:]]))["Glucose"]
    assert line["status"] == "check" and line["why"][0].startswith("the two readers differ: ") and part in line["why"][0]
    assert line["other"]["value"] == "107" and line.get(part) == value


def test_what_only_one_reader_saw_is_asked(report):
    report.read["pages"] = [page(TABLE[1:], "picture")]
    lines = by_name(report(rows=[ROWS[0], *ROWS[2:]]))
    assert lines["Glucose"]["status"] == lines["Hemoglobin A1c"]["status"] == "check"
    assert lines["Potassium"]["status"] == "ok"


def test_a_misread_name_is_one_line_not_two(report):
    report.read["pages"] = [page([("Remog1obin Ale", *TABLE[1][1:]), *TABLE[2:]], "picture")]
    answer = report(rows=ROWS[1:])
    assert [line["name"] for line in answer["lines"]] == [r[0] for r in TABLE[1:]]
    assert by_name(answer)["Hemoglobin A1c"]["other"]["name"] == "Remog1obin Ale"


def test_with_the_mac_alone_every_line_of_a_picture_is_checked(report):
    report.ctx.config["lab_reports"] = "mac"
    report.read["pages"] = [page(TABLE, "picture")]
    answer = report(rows=ROWS)  # rows are not used: the user did not allow the agent's reading
    assert {line["status"] for line in answer["lines"]} == {"check"}
    assert "error" in report(ref=answer["ref"], confirm=True)


def test_a_tilted_photo_keeps_each_value_beside_its_name():
    tilted = page(TABLE, "picture")
    for piece in tilted["lines"]:
        piece[2], piece[4] = piece[2] + 0.05 * piece[1], 0.05  # more than one row's height across the page
    lines, _ = labreport.merge([tilted], ROWS)
    assert [(line["name"], line["value"], line["status"]) for line in lines] == [(r["name"], r["value"], "ok") for r in ROWS]


# ---------------------------------------------------------------- saving, correcting, undoing

def test_nothing_is_saved_before_the_yes_and_then_only_what_was_confirmed(report):
    report.read["pages"] = [page([("Glucose", "1321", "mg/dL", "70 - 99"), *TABLE[1:]])]
    answer = report()
    assert by_name(answer)["Glucose"]["status"] == "check" and stored() == {}
    saved = report(ref=answer["ref"], confirm=True)
    assert saved["results"] == 5 and saved["not_saved"] == [1] and "Glucose" not in stored()
    fixed = report(ref=answer["ref"], fixes=[{"line": 1, "value": "132", "flag": "H"}])
    assert "Glucose" not in stored()
    assert report(ref=fixed["ref"], confirm=True)["results"] == 6
    row = stored()["Glucose"]
    assert (row["value_num"], row["unit"], row["ref_low"], row["ref_high"], row["interpretation"], row["effective_at"]) == (
        132, "mg/dL", 70, 99, "High", "2025-03-14")
    assert "Read from a report, page 1, and confirmed by the user" in row["raw_json"]
    assert row["code"] is None  # no code is made up


def test_the_values_are_stored_as_a_hospital_would_have_sent_them(report):
    answer = report()
    report(ref=answer["ref"], confirm=True)
    rows = stored()
    assert json.loads(rows["TSH"]["raw_json"])["valueQuantity"]["comparator"] == "<"
    assert rows["Nitrite"]["value_text"] == "Negative" and rows["eGFR"]["ref_low"] == 60
    with closing(open_vault()) as vault:
        point = fhir.observation_series(vault, "Glucose")["points"][0]
    assert point["value"] == 107 and point["read_from"] == {
        "ref": answer["ref"], "note": "Read from a report, page 1, and confirmed by the user"}


def test_checked_lines_stay_when_the_day_is_corrected(report):
    report.read["pages"] = [page([("Glucose", "1321", "mg/dL", "70 - 99"), *TABLE[1:]])]
    ref = report()["ref"]
    assert report(ref=ref, checked=[1], confirm=True)["results"] == 6
    assert report(ref=ref, date="2025-03-15")["needs_confirmation"]
    assert stored()["Glucose"]["effective_at"] == "2025-03-14"
    assert report(ref=ref, confirm=True)["results"] == 6
    assert {row["effective_at"] for row in stored().values()} == {"2025-03-15"}


def test_without_a_day_nothing_is_saved(report):
    report.read["pages"] = [page(TABLE, collected="Collected: 03/04/2025")]
    ref = report()["ref"]
    assert "day of the blood draw is missing" in report(ref=ref, confirm=True)["error"] and stored() == {}
    assert report(ref=ref, confirm=True, date="2025-04-03")["saved"]


def test_the_agent_cannot_take_a_report_out(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    draft = labreport.folder(ref.split(":")[1]) / "draft.json"
    before = draft.read_bytes(), stored()
    for more in ({}, {"confirm": True}, {"confirm": True, "skip": [1]}, {"confirm": True, "fixes": [{"line": 1, "value": "1"}]}):
        answer = report(ref=ref, remove=True, **more)
        assert answer["removed"] is False and answer["user_command"] == f"/caduceus remove {ref}" and answer["saved_results"] == 6
    say = lambda line: tools.command(report.ctx, line)
    shown = say(f"remove {ref}")
    assert "my report.pdf" in shown and "6 results" in shown
    for wrong in (f"remove {ref} confirm", f"remove {ref} confirm AAAAAA", f"remove {ref} confirm {shown[-6:]}",
                  "remove lab_report:0000000000000000 confirm AAAAAA", "remove lab_report:../../x", "remove lab_report:"):
        assert not say(wrong).startswith("Removed")  # the open code is used up by the first wrong try
    assert (draft.read_bytes(), stored()) == before


def test_a_code_does_not_cover_a_report_that_changed_since(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    code = tools.command(report.ctx, f"remove {ref}")[-6:]
    report(ref=ref, fixes=[{"line": 1, "value": "101"}], confirm=True)
    assert "changed since" in tools.command(report.ctx, f"remove {ref} confirm {code}") and len(stored()) == 6


def test_undo_takes_out_every_result_and_the_kept_copies(report):
    from caduceus.core.paths import data_dir

    ref = report()["ref"]
    report(ref=ref, confirm=True)
    report.ctx.config["lab_reports"] = "off"  # undoing works all the same
    assert report(ref=ref, remove=True)["saved_results"] == 6 and len(stored()) == 6
    assert take_out(report, ref).startswith("Removed.")
    assert stored() == {} and not [p for p in data_dir().rglob("*") if p.is_file() and b"made up" in p.read_bytes()[:40]]
    with closing(open_vault()) as vault:
        assert vault.execute("SELECT count(*) FROM source_artifact").fetchone()[0] == 0
        assert vault.execute("SELECT count(*) FROM search_doc WHERE kind='observation'").fetchone()[0] == 0


def test_the_first_call_never_saves(report):
    for more in ({"confirm": True}, {"fixes": [{"line": 1, "value": "1"}]}, {"checked": [1]}):
        assert "has to see the lines first" in report(**more)["error"]
    assert stored() == {}


def test_a_wrong_argument_leaves_an_earlier_report_as_it_was(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    for more in ({"date": "03/14/2025"}, {"rows": 5}):
        assert "error" in report(**more)
    for more in ({"fixes": [{"line": 99}]}, {"fixes": [{"line": 1, "value": ""}]}, {"fixes": 5}, {"fixes": [{"line": True}]}, {"checked": 5},
                 {"checked": [99]}):
        assert "internal" not in report(ref=ref, confirm=True, **more)["error"]
    assert take_out(report, ref).startswith("Removed.")


def test_reading_the_file_again_keeps_the_corrections_of_a_saved_report(report):
    report.read["pages"] = [page([("Glucose", "1321", "mg/dL", "70 - 99"), *TABLE[1:]])]
    ref = report()["ref"]
    report(ref=ref, fixes=[{"line": 1, "value": "132"}], confirm=True)
    report(ref=ref, date="2025-03-15")
    again = report()
    assert by_name(again)["Glucose"]["value"] == "132" and again["date"] == "2025-03-15"


def test_a_failure_while_saving_leaves_the_earlier_results(report, monkeypatch):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    monkeypatch.setattr(fhir, "_observations", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert "error" in report(ref=ref, date="2025-03-15", confirm=True)
    monkeypatch.setattr(fhir, "_observations", lambda *a, **k: (_ for _ in ()).throw(ValueError("unreadable")))
    assert "nothing was changed" in report(ref=ref, confirm=True)["error"]
    assert len(stored()) == 6 and {row["effective_at"] for row in stored().values()} == {"2025-03-14"}


def test_the_user_can_leave_out_a_line(report):
    ref = report()["ref"]
    assert report(ref=ref, skip=[1], confirm=True)["not_saved"] == [1] and "Glucose" not in stored()
    assert report(ref=ref, confirm=True)["results"] == 5  # and it stays out
    assert report(ref=ref, checked=[1], confirm=True)["results"] == 6
    assert report(ref=ref, skip=[1], confirm=True)["results"] == 5 and "Glucose" not in stored()


def test_a_result_the_hospital_corrected_does_not_block_the_others(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
        fhir.ingest(vault, hospital(status="corrected", valueQuantity={"value": 110, "unit": "mg/dL"}), None)
    answer = report(ref=ref, confirm=True)
    assert answer["already_in_the_records"] == [1] and stored()["Glucose"]["value_num"] == 110 and len(stored()) == 6
    answer = report(ref=ref, fixes=[{"line": 1, "value": "109"}], confirm=True)  # another value is another statement
    assert "already_in_the_records" not in answer and answer["results"] == 6


def test_a_corrected_result_is_known_also_after_the_lines_got_other_numbers(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
        fhir.ingest(vault, hospital(status="corrected", valueQuantity={"value": 110, "unit": "mg/dL"}), None)
    take_out(report, ref)
    report.read["pages"] = [page([*TABLE[1:], TABLE[0]])]
    answer = report()
    assert by_name(answer)["Glucose"]["status"] == "already in the records" and by_name(answer)["Glucose"]["line"] == 6
    assert report(ref=ref, confirm=True)["results"] == 5 and stored()["Glucose"]["value_num"] == 110


def test_a_word_is_known_from_the_records_without_its_unit(report):
    report.read["pages"] = [page([*TABLE, ("Protein", "Negative", "mg/dL", "Negative")])]
    sent = {k: v for k, v in hospital(code={"text": "Protein"}, valueString="Negative").items() if k != "valueQuantity"}
    with closing(open_vault()) as vault:
        fhir.ingest(vault, sent, None)
    assert by_name(report())["Protein"]["status"] == "already in the records"


@pytest.mark.parametrize("others", ["none", "left out", "unchecked"])
@pytest.mark.parametrize("wrong", ["a misread digit", "the decimal sign"])
def test_a_corrected_result_that_the_hospital_already_sent_leaves_no_old_value(report, wrong, others):
    """The corrected line isn't saved again, because the records have it; the wrong one of this report has to go all the same."""
    row, right = ((("Glucose", "170", "mg/dL", "70-200"), 107) if wrong == "a misread digit" else (("Glucose", "250.000", "mg/dL", "150.000-400.000"), 250000))
    rest = {"none": [], "left out": [("Sodium", "140", "mmol/L", "135-145")], "unchecked": [("Hepatitis C Antibody", "Reactive", "", "Non-Reactive")]}[others]
    report.read["pages"] = [page([row, *rest])]
    ref = report()["ref"]
    first = {"decimal_sign": "."} if wrong == "the decimal sign" else {}
    report(ref=ref, **first)
    report(ref=ref, confirm=True, checked=[1], **({"skip": [2]} if others == "left out" else {}))
    assert [r["value_num"] for r in stored().values()] == [250 if first else 170]
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(valueQuantity={"value": right, "unit": "mg/dL"}), None)
    change = {"decimal_sign": ","} if first else {"fixes": [{"line": 1, "value": "107"}]}
    assert by_name(report(ref=ref, **change))["Glucose"]["status"] == "already in the records"
    answer = report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        rows = vault.execute("SELECT name,value_num FROM observation").fetchall()
    assert [r["value_num"] for r in rows] == [right] and answer["withdrawn"] == 1 and answer["already_in_the_records"] == [1]
    assert "error" in report(ref=ref, confirm=True)  # nothing is left to take out


def test_a_saved_line_that_is_left_out_goes_with_the_outdated_one(report):
    report.read["pages"] = [page([("Glucose", "170", "mg/dL", "70-200"), ("Sodium", "140", "mmol/L", "135-145")])]
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    assert "every line is left out" in report(ref=ref, confirm=True, skip=[1, 2])["error"] and len(stored()) == 2
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
    answer = report(ref=ref, confirm=True, fixes=[{"line": 1, "value": "107"}], skip=[2])
    assert answer["withdrawn"] == 2 and {n: r["value_num"] for n, r in stored().items()} == {"Glucose": 107}


def test_the_reply_names_an_outdated_value_also_if_another_line_is_saved(report):
    report.read["pages"] = [page([("Glucose", "170", "mg/dL", "70-200"), ("Sodium", "140", "mmol/L", "135-145")])]
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
    report(ref=ref, fixes=[{"line": 1, "value": "107"}])
    answer = report(ref=ref, confirm=True)
    assert (answer["withdrawn"], answer["results"], answer["already_in_the_records"]) == (1, 1, [1])
    assert {n: r["value_num"] for n, r in stored().items()} == {"Glucose": 107, "Sodium": 140}
    assert "withdrawn" not in report(ref=ref, confirm=True)


def test_an_outdated_value_goes_alone(report):
    """What the hospital sent, another report states or the user approved from this report stays."""
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
    answer = report()
    report(ref=answer["ref"], confirm=True)
    before = stored()
    assert "error" not in report(ref=answer["ref"], confirm=True) and stored().keys() == before.keys()
    with closing(open_vault()) as vault:
        assert labreport.drop_outdated(vault, labreport.load(answer["ref"].split(":")[1])) == 0
    assert stored().keys() == before.keys()


def test_a_result_that_report_and_hospital_state_together_is_never_outdated(report):
    report.read["pages"] = [page(TABLE[:1])]
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
    assert by_name(report(ref=ref))["Glucose"]["status"] == "already in the records"
    with closing(open_vault()) as vault:
        assert labreport.drop_outdated(vault, labreport.load(ref.split(":")[1])) == 0
    assert "already in the records" in report(ref=ref, confirm=True)["error"] and stored()["Glucose"]["value_num"] == 107


def test_leaving_out_every_line_points_to_undo(report):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    assert "/caduceus remove lab_report:" in report(ref=ref, skip=[1, 2, 3, 4, 5, 6], confirm=True)["error"] and len(stored()) == 6


def test_a_urine_result_does_not_take_the_place_of_the_blood_result(report):
    report(ref=report()["ref"], confirm=True)
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(id="u", specimen={"display": "Urine"}, effectiveDateTime="2025-03-14T08:00:00Z"), None)
        points = fhir.observation_series(vault, "Glucose")["points"]
    assert [p["value"] for p in points] == [107] and "read_from" in points[0]


def test_removing_can_be_repeated_if_a_page_picture_cannot_be_deleted(report, monkeypatch):
    """Whatever stays carries the name and date of birth, so the report must still be there to be removed."""
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    place, real = labreport.folder(ref.split(":")[1]), labreport.Path.unlink
    (place / "page-1.png").write_bytes(b"picture")

    def busy(self, *args, **kwargs):
        if self.name == "page-1.png":
            raise OSError("busy")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(labreport.Path, "unlink", busy)
    assert "Not everything could be removed" in take_out(report, ref) and (place / "draft.json").is_file()
    monkeypatch.setattr(labreport.Path, "unlink", real)
    assert take_out(report, ref).startswith("Removed.") and not place.exists() and stored() == {}


@pytest.mark.parametrize("shared", ["another kind", "an import"])
def test_removing_a_report_never_takes_the_file_of_an_import(report, shared):
    """They can't share a file today, because both look at the content. If that ever changes, nothing may be lost."""
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    with closing(open_vault()) as vault:
        source = vault.execute("SELECT * FROM source_artifact").fetchone()
        with write_txn(vault):
            if shared == "an import":
                vault.execute("INSERT INTO import_run(source_id,parser,parser_version,status,started_at) VALUES (?,'fhir','1','succeeded','2025-01-01')", (source["id"],))
            else:
                vault.execute("UPDATE source_artifact SET kind='fhir'")
    assert take_out(report, ref).startswith("Removed.") and stored() == {}
    with closing(open_vault()) as vault:
        assert vault.execute("SELECT count(*) FROM source_artifact").fetchone()[0] == 1
    assert (labreport.reports_dir().parent / source["stored_path"]).is_file() and not labreport.folder(ref.split(":")[1]).exists()


def test_a_database_error_says_that_removing_can_be_repeated(report, monkeypatch):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    real = labreport._clear
    monkeypatch.setattr(labreport, "_clear", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk is full")))
    assert "Not everything could be removed" in take_out(report, ref)
    monkeypatch.setattr(labreport, "_clear", real)
    assert take_out(report, ref).startswith("Removed.") and stored() == {}


def test_undo_can_be_repeated_if_deleting_the_original_fails(report, monkeypatch):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    real = labreport.shutil.rmtree
    monkeypatch.setattr(labreport.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(OSError("busy")))
    assert "Not everything could be removed" in take_out(report, ref)
    monkeypatch.setattr(labreport.shutil, "rmtree", real)
    assert take_out(report, ref).startswith("Removed.") and stored() == {}


def test_a_long_report_says_what_is_missing(report):
    report.read["pages"] = [page([(f"Test x{chr(97 + i % 26)}{chr(97 + i // 26)} name", "5", "mg/dL", "1 - 9") for i in range(450)])]
    answer = report()
    assert len(answer["lines"]) == 400 and answer["lines_left_out"] == 50


def hospital(source_id=None, **more):
    return {"resourceType": "Observation", "id": "h1", "status": "final", "code": {"text": "Glucose"}, "effectiveDateTime": "2025-03-14",
            "valueQuantity": {"value": 107, "unit": "mg/dL"}, **more}


def test_a_result_already_on_file_is_not_saved_twice(report):
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(), None)
    answer = report()
    assert by_name(answer)["Glucose"]["status"] == "already in the records"
    assert report(ref=answer["ref"], confirm=True)["results"] == 5
    with closing(open_vault()) as vault:
        assert vault.execute("SELECT count(*) FROM observation WHERE name='Glucose'").fetchone()[0] == 1


@pytest.mark.parametrize("on_file, status", [("<0.4", "already in the records"), (0.4, "ok")])
def test_a_sign_belongs_to_the_value(report, on_file, status):
    value = {"valueString": on_file} if isinstance(on_file, str) else {"valueQuantity": {"value": on_file, "unit": "mIU/L"}}
    if isinstance(on_file, str):
        value = {"valueQuantity": {"value": 0.4, "comparator": "<", "unit": "mIU/L"}}
    with closing(open_vault()) as vault:
        fhir.ingest(vault, {**hospital(), "code": {"text": "TSH"}, **value}, None)
    assert by_name(report())["TSH"]["status"] == status


@pytest.mark.parametrize("identity", ["h1", None])
def test_undo_keeps_a_result_that_the_hospital_sent_later(report, identity):
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    sent = {k: v for k, v in hospital(referenceRange=[{"low": {"value": 65}, "high": {"value": 110}}], id=identity).items() if v}
    with closing(open_vault()) as vault:
        fhir.ingest(vault, sent, None)
        assert "read_from" not in fhir.observation_series(vault, "Glucose")["points"][0]
    take_out(report, ref)
    assert set(stored()) == {"Glucose"}
    row = stored()["Glucose"]  # with the hospital's range, and nothing of the report
    assert (row["ref_low"], row["ref_high"], row["interpretation"]) == (65, 110, None) and "Read from a report" not in row["raw_json"]


def test_a_coded_copy_from_the_hospital_does_not_double_the_point(report):
    report(ref=report()["ref"], confirm=True)
    coded = {"coding": [{"system": "http://loinc.org", "code": "2345-7", "display": "Glucose"}]}
    with closing(open_vault()) as vault:
        fhir.ingest(vault, hospital(code=coded), None)
        points = fhir.observation_series(vault, "Glucose")["points"]
    assert [p["value"] for p in points] == [107] and "read_from" not in points[0]


# ---------------------------------------------------------------- privacy, limits

def test_it_is_off_until_the_user_switches_it_on(report):
    del report.ctx.config["lab_reports"]
    assert "Reading lab reports is off" in report()["error"] and "not a Mac" not in report()["error"]


def test_without_a_mac_it_says_that_every_line_has_to_be_checked(report, monkeypatch):
    del report.ctx.config["lab_reports"]
    monkeypatch.setattr(labreport, "mac_available", lambda: False)
    assert "not a Mac" in report()["error"] and "checks every line" in report()["error"]


@pytest.mark.parametrize("mode", ["mac", "both"])
def test_the_words_of_a_row_beside_a_result_are_only_on_the_page(report, mode):
    """It can be the patient's name."""
    report.ctx.config["lab_reports"] = mode
    report.read["pages"] = [page([("Jane Example", "", "", ""), *TABLE])]
    answer = report()
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    assert "Jane" not in json.dumps(answer) and "may belong to the name: Jane Example" in text
    assert "the row above may belong to the name: the user can see it on the check page" in answer["lines"][0]["why"]


def test_a_hidden_subject_in_the_row_above_hides_the_line(report):
    report.read["pages"] = [page([("BRCA1 mutation", "", "", ""), *TABLE])]
    report.ctx.config["hidden_categories"] = ["cancer_risk"]
    answer = report()
    assert answer["withheld"] and "BRCA" not in json.dumps(answer) and TABLE[0][0] not in by_name(answer)


def test_a_hidden_subject_is_neither_shown_nor_saved_nor_on_the_page(report):
    report.read["pages"] = [page([*TABLE, ("BRCA1 mutation screen", "Positive", "", "Negative")])]
    report.ctx.config["hidden_categories"] = ["cancer_risk"]
    answer = report()
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    assert "BRCA" not in json.dumps(answer) + text and answer["withheld"]
    report(ref=answer["ref"], confirm=True)
    assert "BRCA" not in " ".join(stored())


def test_a_hidden_subject_stays_hidden_if_only_the_mac_spells_it_right(report):
    report.read["pages"] = [page([*TABLE, ("BRCA1 mutation screen", "", "", "")], "picture")]
    report.ctx.config["hidden_categories"] = ["cancer_risk"]
    assert "BRCA" not in json.dumps(report(rows=[*ROWS, {"name": "BRCAl mutation screen", "value": "Positive", "range": "Negative"}]))


def test_what_was_hidden_when_the_user_looked_is_not_saved(report):
    report.read["pages"] = [page([*TABLE, ("BRCA1 mutation screen", "Positive", "", "Negative")])]
    report.ctx.config["hidden_categories"] = ["cancer_risk"]
    ref = report()["ref"]
    assert "no line 7" in report(ref=ref, fixes=[{"line": 7, "name": "Test"}])["error"]
    report.ctx.config["hidden_categories"] = []
    answer = report(ref=ref, confirm=True)
    assert answer["not_saved"] == [7] and answer["results"] == 6
    report(ref=ref)  # now it is listed
    assert report(ref=ref, confirm=True)["results"] == 7


def test_a_result_hidden_after_saving_stays_when_the_day_is_corrected(report):
    report.read["pages"] = [page([*TABLE, ("BRCA1 mutation screen", "Positive", "", "Negative")])]
    ref = report()["ref"]
    report(ref=ref, confirm=True)
    report.ctx.config["hidden_categories"] = ["cancer_risk"]
    answer = report(ref=ref, date="2025-03-15", confirm=True)
    assert "BRCA" not in json.dumps(answer) and "BRCA1 mutation screen" in stored()


@pytest.mark.parametrize("mac, agent", [("BRCA1 mutation screen", "BRCAl mutation screen"), ("BRCAl mutation screen", "BRCA1 mutation screen"),
                                        ("Depression score", "Deprossion score")])
def test_a_hidden_subject_stays_hidden_if_one_reader_misspells_it(report, mac, agent):
    report.read["pages"] = [page([*TABLE, (mac, "Positive", "", "Negative")], "picture")]
    report.ctx.config["hidden_categories"] = ["cancer_risk", "mental_health"]
    answer = report(rows=[*ROWS, {"name": agent, "value": "Positive", "range": "Negative"}])
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    assert not re.search("BRCA|Depr", json.dumps(answer) + text) and answer["withheld"]


def test_a_hidden_subject_does_not_show_in_a_reason_or_the_file_name(report):
    report.read["pages"] = [page([("Score", "5", "screening for depression", "0 - 9"), *TABLE], "picture")]
    report.ctx.config["hidden_categories"] = ["mental_health"]
    report.path = report.path.rename(report.path.with_name("depression.pdf"))
    answer = report(path=str(report.path), rows=ROWS)
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    assert "depression" not in (json.dumps(answer) + text).lower()


def test_rows_that_were_not_read_are_counted_and_shown_only_on_the_page(report):
    report.read["pages"] = [page([TABLE[0], ("Patient: Jane Example DOB 01/02/1980", "", "", ""), *TABLE[1:]])]
    answer = report()
    text = labreport.folder(answer["ref"].split(":")[1]).joinpath("check.html").read_text()
    assert answer["unread"] == [{"page": 1, "lines": 1}] and "Jane" not in json.dumps(answer) and "Jane" in text


def test_hidden_records_close_the_whole_function(report):
    report.ctx.config["hidden_categories"] = ["records"]
    assert "hidden by the user's privacy settings" in report()["error"]


def test_the_page_shows_text_from_the_report_as_text(report):
    report.read["pages"] = [page([("Glucose<script>x</script>", "107 H", "mg/dL", "70 - 99")])]
    assert "<script" not in labreport.folder(report()["ref"].split(":")[1]).joinpath("check.html").read_text()


@pytest.mark.parametrize("ref", ["../../x", "lab_report:../x", "0" * 16, "x" * 16])
def test_a_wrong_ref_is_refused(report, ref):
    assert report(ref=ref, confirm=True)["error"] == "no report with that ref"


def test_other_files_are_refused(report, tmp_path):
    (tmp_path / "a.pdf").write_text("not a pdf")
    assert "not a PDF or a picture" in report(path=str(tmp_path / "a.pdf"))["error"]


def test_without_a_mac_the_agents_reading_is_checked_line_by_line(report, monkeypatch, tmp_path):
    monkeypatch.setattr(labreport, "mac_available", lambda: False)
    monkeypatch.setattr(labreport, "read_on_mac", lambda *_: pytest.fail("no Mac"))
    pdf = report()["error"]
    assert "can only be read on a Mac" in pdf and "rows" not in pdf
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\n made up")
    assert "Look at it yourself" in report(path=str(photo))["error"]
    answer = report(path=str(photo), rows=ROWS, date="2025-03-14")
    assert {line["status"] for line in answer["lines"]} == {"check"}


@pytest.mark.parametrize("rows", [None, ROWS])
def test_with_mac_on_another_computer_the_agent_is_never_asked_to_read(report, monkeypatch, rows):
    report.ctx.config["lab_reports"] = "mac"
    monkeypatch.setattr(labreport, "mac_available", lambda: False)
    answer = report(**({"rows": rows} if rows else {}))
    assert "Never read it yourself" in answer["error"] and "lines" not in answer


def test_the_check_page_is_for_the_user(report):
    assert "never open it yourself" in report()["instruction"]


# ---------------------------------------------------------------- the real reader

@pytest.fixture
def real(fake_ctx, tmp_path):
    fake_ctx.config["lab_reports"] = "both"
    return lambda path, **args: json.loads(tools.make_handler("caduceus_capture", fake_ctx)({"op": "lab_report", "path": str(path), **args}))


@mac
def test_a_real_pdf_is_read_without_a_question(real, tmp_path):
    answer = real(pdf(tmp_path / "r.pdf"))
    got = {n: (line["value"], line.get("flag"), line.get("unit"), line["status"]) for n, line in by_name(answer).items()}
    assert got["Glucose"][:3] == ("107", "High", "mg/dL") and got["TSH"][:3] == ("<0.40", "Low", "mIU/L")
    # Every macOS version reads the picture of the page a little differently, so one needless question is allowed.
    assert len(got) == 6 and [g[3] for g in got.values()].count("ok") >= 5 and answer["date"] == "2025-03-14"


@mac
def test_a_scan_a_photo_and_a_turned_photo_are_read_as_pictures(real, tmp_path):
    flat = picture(pdf(tmp_path / "r.pdf"), tmp_path / "flat.jpg")
    for path in (scan(flat, tmp_path / "scan.pdf"), flat, picture(flat, tmp_path / "tilt.png", "-r", "2", "--padColor", "FFFFFF")):
        assert real(path)["needs_rows"], path.name
        lines = by_name(real(path, rows=ROWS))
        assert set(lines) == {r["name"] for r in ROWS}, path.name
        assert sum(line["status"] == "ok" for line in lines.values()) >= 4, path.name


@mac
def test_a_photo_taken_sideways_is_turned(real, tmp_path):
    side = picture(picture(pdf(tmp_path / "r.pdf"), tmp_path / "flat.jpg"), tmp_path / "side.jpg", "-r", "270").read_bytes()
    exif = b"Exif\0\0MM\0*\0\0\0\x08\0\x01\x01\x12\0\x03\0\0\0\x01\0\x06\0\0\0\0\0\0"  # orientation 6: turn it to the right
    path = tmp_path / "phone.jpg"
    path.write_bytes(side[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + side[2:])
    real(path)
    assert sum(line["status"] == "ok" for line in real(path, rows=ROWS)["lines"]) >= 4


@mac
def test_a_scan_with_a_wrong_text_layer_is_not_trusted(real, tmp_path):
    flat = picture(pdf(tmp_path / "r.pdf"), tmp_path / "flat.jpg")
    layer = [(60, 715, "Collected: 2025-03-14"), *((x, 670 - 30 * i, c) for i, row in enumerate([("Glucose", "101 H", "mg/dL", "70 - 99"), *TABLE[1:]])
                                                   for x, c in zip((60, 230, 320, 450), row) if c)]
    lines = by_name(real(scan(flat, tmp_path / "layer.pdf", layer)))
    assert lines["Glucose"]["status"] == "check" and "picture differ" in lines["Glucose"]["why"][0]


@mac
def test_the_reader_gets_no_secrets_and_opens_no_connection(tmp_path, monkeypatch):
    seen = {}
    run = subprocess.run
    monkeypatch.setenv("FIRECRAWL_API_KEY", "x" * 8)
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: seen.update(kw, command=command) or run(command, **kw))
    labreport.read_on_mac(pdf(tmp_path / "r.pdf"), tmp_path)
    assert set(seen["env"]) <= {"HOME", "TMPDIR", "USER", "LANG", "PATH"}
    script = labreport.Path(seen["command"][3]).read_text()
    assert not re.search(r"NSURLSession|NSURLConnection|doShellScript|NSTask|https?:", script)


@mac
def test_a_damaged_pdf_gives_a_plain_answer(real, tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4 nothing here")
    assert real(tmp_path / "bad.pdf")["error"] == "this Mac could not read the file"
