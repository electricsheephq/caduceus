"""Laboratory reports from a PDF or a photo (#19). Nothing is saved until the user has agreed.

Two readers: this Mac (``mac_read.js``: PDFKit and Vision, no network), and, if the setting allows it, the agent, which passes
what it saw as ``rows``. A line counts as read when the PDF holds its text, or when both readers of a picture agree. Every other
line is marked, and is saved only if the user has checked it. Confirmed lines become FHIR Observations and take the usual import."""
from __future__ import annotations

import difflib
import html
import json
import os
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

from ..core import sources
from ..core.contracts import SourceKind
from ..core.db import write_txn
from ..core.paths import reports_dir
from ..core.policy import Category
from . import fhir

OSASCRIPT, MAX_PAGES, MAX_BYTES, MAX_LINES = Path("/usr/bin/osascript"), 40, 60 << 20, 400
PREFIX = fhir.REPORT_PREFIX
_FLAGS = {"h": "High", "hh": "High", "high": "High", "↑": "High", "l": "Low", "ll": "Low", "low": "Low", "↓": "Low",
          "a": "Abnormal", "abnormal": "Abnormal", "*": "Abnormal"}
_NUM = r"\d+(?:[.,]\d+)*"
_WORD = r"(?:non[- ]?reactive|not detected|none seen|none detected|negative|positive|detected|reactive|trace|normal|absent|present)"
_VALUE = re.compile(rf"(?<!\S)(?P<sign>[<>≤≥]=?)?\s?(?P<num>{_NUM})(?P<glued>HH|LL|H|L)?(?=\s|$)|(?<!\S)(?P<word>{_WORD})(?=\s|$)", re.I)
_RANGE = re.compile(rf"\(?\s*(?:(?P<low>{_NUM})\s*(?:-|–|—|to)\s*(?P<high>{_NUM})|(?P<op><=?|>=?|≤|≥)\s*(?P<one>{_NUM}))\s*\)?(?=\s|$)")
_UNIT = re.compile(r"(?:(?:[xX×]\s?)?10[\^*]?\d+/\S+|mL/min/1[.,]73\s?m\S{0,2}|% of total Hgb|[A-Za-zµμ%‰/][^\s<>]*)(?:\s\(calc\))?(?=\s|$)", re.I)
# A word after a number is a unit only if it looks like one: "in 3 months" is a sentence.
_KNOWN_UNIT = re.compile(r".*[/%‰].*|fl|pg|ng|[µμu]?iu|u|sec(?:onds?|s)?|s|ratio|index|inr|mm|cm|[mk]?pa|mmhg|mosm|meq|mmol|[µμu]mol|g|mg|kg|"
                         r"titer|s/co|au|copies|log|score|units?", re.I)
_NAME_NUMBER = re.compile(r"^25 |\b(?:b 1|b 2|b 6|b 12|ca 125|omega 3|omega 6)\b", re.I)  # part of the test's own name
_LAB_CODE = re.compile(r"(?<!\S)0\d(?=\s|$)")  # "01": which laboratory did the test
_NO_TEST = re.compile(r"\b(?:age|dob|born|birth|phone|tel|fax|page|patient|id|mrn|account|accession|address|street|zip|room|order|"
                      r"collected|received|reported|printed|date|time|specimen|sample)\b", re.I)
_DATE_LABEL = re.compile(r"\b(?:collected|collection|drawn|draw date|date of service|specimen date|sample date)\b", re.I)
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}


class ReportError(ValueError):
    """Something the user can act on."""


# ---------------------------------------------------------------- reading

def _suffix(path: Path) -> str:
    with path.open("rb") as stream:
        head = stream.read(16)
    for magic, suffix in ((b"%PDF", ".pdf"), (b"\x89PNG", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"II*\0", ".tif"), (b"MM\0*", ".tif")):
        if head.startswith(magic):
            return suffix
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"msf1", b"heim", b"heis"):
        return ".heic"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    raise ReportError("not a PDF or a picture (PNG, JPEG, HEIC, TIFF or WebP)")


def mac_available() -> bool:
    return sys.platform == "darwin" and OSASCRIPT.is_file()


def read_on_mac(path: Path, out: Path) -> dict:
    """Read *path* on this machine. The child gets no secrets in its environment and opens no connection."""
    command = [str(OSASCRIPT), "-l", "JavaScript", str(Path(__file__).with_name("mac_read.js")), str(path), str(out), str(MAX_PAGES)]
    env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "USER", "LANG") if key in os.environ} | {"PATH": "/usr/bin:/bin"}
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=300, env=env, stdin=subprocess.DEVNULL, check=False)
        found = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        found = None
    if not isinstance(found, dict):
        raise ReportError("this Mac could not read the file")
    if found.get("locked"):
        raise ReportError("the PDF is locked with a password. Save a copy without a password; never send the password in the chat")
    return found


def visual_rows(page: dict) -> list[dict]:
    """Put pieces of text that stand beside each other into one row, also in a photo that is a little tilted."""
    pieces = [(str(t), float(x), float(y), float(h), s) for t, x, y, h, s in page["lines"] if str(t).strip()]
    if not pieces:
        return []
    height = statistics.median(p[3] for p in pieces) or 0.01
    slope = 0.0
    if page["how"] == "picture":
        told = [p[4] for p in pieces if p[4]]
        middle = statistics.median(told) if told else 0.0

        def spread(s):  # how far apart the rows' members lie, and how many rows it takes
            rows = _cluster([(y - s * x, 0) for _, x, y, _, _ in pieces], height)
            return len(rows), sum(max(v) - min(v) for v in ([y for y, _ in r] for r in rows))

        slope = min((middle + step / 1000 for step in range(-45, 46, 3)), key=lambda s: (*spread(s), abs(s - middle)))
    rows = _cluster([(y - slope * x, (x, t, y)) for t, x, y, _, _ in pieces], height)
    out = []
    for row in rows:
        cells = sorted(cell for _, cell in row)
        out.append({"text": " ".join(" ".join(t for _, t, _ in cells).split()), "cells": [t for _, t, _ in cells],
                    "top": max(0.0, min(y for *_, y in cells) - height), "bottom": min(1.0, max(y for *_, y in cells) + height)})
    return out


def _cluster(items, height):
    rows = []
    for item in sorted(items, key=lambda i: i[0]):
        if rows and item[0] - statistics.fmean(y for y, _ in rows[-1]) <= height * 0.55:
            rows[-1].append(item)
        else:
            rows.append([item])
    return rows


# ---------------------------------------------------------------- one line

def number(text):
    """(number, sure): a comma can be a decimal sign or a thousands sign, so it is never taken as sure."""
    if not text:
        return None, True
    if "," not in text:
        return (fhir._number(float(text)), True) if text.count(".") <= 1 else (None, False)
    if "." in text or re.fullmatch(r"\d{1,3}(?:,\d{3})+", text):
        return (fhir._number(float(text.replace(",", ""))), False) if text.count(".") <= 1 else (None, False)
    return (fhir._number(float(text.replace(",", "."))), False) if text.count(",") == 1 else (None, False)


def parse_line(text: str, loose=False) -> dict | None:
    """Name, value, flag, unit and range of one row; None if any part of it can't be placed.

    *loose*, for the columns of a picture: what can't be placed is kept as ``rest``, and the line has to be checked."""
    first = None
    text = " ".join(_LAB_CODE.sub(" ", str(text)).split())
    for match in _VALUE.finditer(text):
        name, rest = text[:match.start()].strip(" :.|"), text[match.end():].strip(" |")
        if _RANGE.match(text, match.start()) and not match["sign"]:
            continue  # the range of a line whose value was not seen
        if len(name) < 2 or not re.search(r"[A-Za-z]{2}|^p[Hh]$", name) or _NO_TEST.search(name):
            continue
        found = {"name": name, "value": (match["sign"] or "") + match["num"] if match["num"] else match["word"],
                 "flag": _FLAGS.get((match["glued"] or "").casefold()), "unit": None, "range": None}
        while rest:
            word = rest.split(" ", 1)[0]
            if found["flag"] is None and word.casefold() in _FLAGS:
                found["flag"], rest = _FLAGS[word.casefold()], rest[len(word):].strip(" |")
            elif found["range"] is None and (part := _RANGE.match(rest)):
                found["range"], rest = part[0].strip(), rest[part.end():].strip(" |")
            elif match["word"] and re.fullmatch(_WORD, rest, re.I):
                found["range"], rest = rest, ""
            elif found["unit"] is None and (part := _UNIT.match(rest)):
                found["unit"], rest = part[0].rstrip(".,"), rest[part.end():].strip(" |")
            else:
                break
        if not rest and (found["unit"] or found["range"]) and (found["unit"] or "").casefold() not in ("years", "yrs", "year", "old"):
            return found
        first = first or (rest and {**found, "rest": rest})
    return first or None if loose else None


def limits(text) -> dict:
    part = _RANGE.fullmatch(str(text or "").strip())
    if not part:
        return {}
    if part["low"]:
        low, high = number(part["low"])[0], number(part["high"])[0]
        return {"low": low, "high": high} if low is not None and high is not None and low <= high else {}
    one = number(part["one"])[0]
    return {} if one is None else {"high" if part["op"] in ("<", "<=", "≤") else "low": one}


def _value(line) -> tuple:
    """(sign, number, sure) of a printed value; number is None for words."""
    match = re.fullmatch(rf"([<>≤≥]=?)?\s?({_NUM})", str(line.get("value") or "").strip())
    if not match:
        return None, None, True
    return ({"≤": "<=", "≥": ">="}.get(match[1], match[1]), *number(match[2]))


def doubts(line, flags_used=True) -> list[str]:
    """What the report itself says against this reading: a lost decimal point or an "L" read as 1 rarely fits its range."""
    sign, value, sure = _value(line)
    if _VALUE.search(_NAME_NUMBER.sub(" ", str(line.get("name") or ""))):
        return ["a number in the name: is it an earlier result?"]
    if line.get("unit") and not _KNOWN_UNIT.fullmatch(line["unit"]):
        return ["unknown unit"]
    if value is None:
        return [] if re.fullmatch(_WORD, str(line.get("value") or "").strip(), re.I) else ["the value is not a number"]
    out, bounds, flag = [], limits(line.get("range")), line.get("flag")
    low, high = bounds.get("low"), bounds.get("high")
    if not sure:
        out.append("a comma can mean a decimal point or thousands")
    if line.get("range") and not bounds and not re.fullmatch(_WORD, line["range"], re.I):
        out.append("the normal range could not be read")
    if bounds and not sign:
        above, below = high is not None and value > high, low is not None and value < low
        if flag == "High" and not above or flag == "Low" and not below:
            out.append(f"marked {flag.lower()}, but the value does not fit that")
        elif flags_used and flag is None and (above or below):
            out.append("outside the printed range, but not marked")
        if high and value > high * 5 or low and value < low / 5:
            out.append("far outside the printed range")
    if not line.get("unit"):
        out.append("no unit")
    return out


def _alike(name) -> str:
    """One spelling for a name that a reader may have seen as "Alc" instead of "A1c"."""
    return re.sub(r"[^a-z0-9%]", "", str(name or "").casefold()).translate(str.maketrans("lio", "110"))


def _differences(one, two) -> list[str]:
    """In what the agent's row *two* differs. In a picture both must have seen the same unit and range too."""
    plain = lambda text: re.sub(r"\s", "", str(text or "")).casefold()
    span = lambda line: limits(line.get("range")) or plain(line.get("range"))
    same = {"name": _alike(one["name"]) == _alike(two["name"]), "value": plain(one.get("value")) == plain(two.get("value")),
            "unit": fhir.same_unit(one.get("unit") or "") == fhir.same_unit(two.get("unit") or ""),
            "range": span(one) == span(two), "flag": one.get("flag") == two.get("flag")}
    return [part for part, equal in same.items() if not equal]


def merge(pages, rows=None) -> tuple[list[dict], list[dict]]:
    """All lines of the report, each with ``status`` ok or check and the reasons, and the rows that could not be placed."""
    lines, unread, places = [], [], []
    for page in pages:
        rows_here = visual_rows(page)
        if page["how"] == "picture":
            rows_here = [{**row, "text": _tidy(row["text"])} for row in rows_here]
        places += [(page["page"], row) for row in rows_here]
        seen = visual_rows({"how": "picture", "lines": page["seen"]}) if "seen" in page else None
        found = [(row, parse_line(row["text"], page["how"] == "picture" and len(row["cells"]) > 2)) for row in rows_here]
        hits = [i for i, (_, line) in enumerate(found) if line]
        for i, (row, line) in enumerate(found):
            if line:
                lines.append({**line, "page": page["page"], "top": row["top"], "bottom": row["bottom"],
                              "read": "text" if page["how"] == "text" else "mac",
                              "unlike": seen is not None and not _in_picture(line["value"], row, seen)})
            elif hits and hits[0] < i < hits[-1] and re.search(r"\d", row["text"]):
                unread.append({"page": page["page"], "text": row["text"]})
        if not hits:
            unread.append({"page": page["page"], "text": "(no result found on this page)"})
    left = [clean_row(row) for row in rows or []]
    for line in lines:
        other = next((r for r in left if _alike(r["name"]) == _alike(line["name"]) and r.get("page") in (None, line["page"])), None)
        if other is not None:
            left.remove(other)
            parts = ("value", "unit", "range", "flag")
            if line["read"] == "text":  # the PDF's own letters stay
                if _differences(line, other):
                    line["other"] = {k: other[k] for k in parts}
                continue
            line["name"] = other["name"]
            if not _differences(line, other) and not line.get("rest"):
                line["read"] = "both"
                line.update({k: other[k] for k in parts})  # its spelling of the unit: "mg/dL", not "mg/dl"
            else:  # of two readers of one picture the agent misread less, so its reading is the one proposed
                line["other"] = {k: line[k] for k in parts}
                line.update({k: other[k] for k in parts})
                line.pop("rest", None)
    taken = {(line["page"], line["top"]) for line in lines if line["read"] != "mac" or line.get("other")}
    for row in left:  # the Mac did not see this name; the row that comes closest belongs beside it on the check page
        near = [(_likeness(place, row), n, place) for n, place in places if row.get("page") in (None, n) and (n, place["top"]) not in taken]
        _, page, place = max(near, key=lambda c: c[0], default=(0, 1, None))
        if not place or _likeness(place, row) < 0.8:
            lines.append({**row, "page": row.get("page") or 1, "read": "agent"})
            continue
        taken.add((page, place["top"]))
        mine = next((x for x in lines if (x["page"], x.get("top")) == (page, place["top"])), None)
        spot = {"page": page, "top": place["top"], "bottom": place["bottom"]}
        if mine is None:
            lines.append({**row, **spot, "read": "agent"})
        else:  # the Mac saw this row, but misread its name
            mine.update({**row, **spot, "read": "agent", "other": {k: mine[k] for k in ("name", "value", "unit", "range", "flag")}})
            mine.pop("rest", None)
    lines.sort(key=lambda x: (x["page"], x.get("top", 2)))
    flags_used = any(line.get("flag") for line in lines)
    names = [_alike(line["name"]) for line in lines]
    for n, line in enumerate(lines[:MAX_LINES], 1):
        why = doubts(line, flags_used)
        if rest := line.pop("rest", None):
            why.insert(0, f"not understood: {rest}")
        if line.pop("unlike", False):
            why.insert(0, "the text in the PDF and its picture differ")
        if line.get("other"):
            why.insert(0, "the two readers differ: " + (", ".join(_differences(line, {"name": line["name"], **line["other"]})) or "rest of the line"))
        elif line["read"] in ("mac", "agent"):
            why.insert(0, "read by one reader only")
        if names.count(_alike(line["name"])) > 1:
            why.append("this name is on the report more than once")
        line.update(line=n, why=why, status="check" if [w for w in why if w != "no unit"] else "ok")
    return lines[:MAX_LINES], unread[:60]


def _tidy(text) -> str:
    """What this Mac often makes of a unit or an edge in a blurred photo. Digits and decimal points are never touched."""
    text = re.sub(r"[^\x20-\x7eµμ×°²³‰≤≥–—↑↓]", "", text)
    text = re.sub(r"\b10\s?[°~/*]\s?(\d+)\s?/\s?(\S)", r"10^\1/\2", text)
    text = re.sub(r"\b(m?mo)\s?[1iI|]\s?/\s?[L1]\.?(?=\s|$)", r"\1l/L", text)
    text = re.sub(r"\b([mnpu]?g)\s?/\s?d\s?[Ll1It]\.?(?=\s|$)", r"\1/dL", text)
    return re.sub(r"(?<=\s)[U0]/[L1]\.?(?=\s)", "U/L", text)


def _likeness(place, row) -> float:
    """How close the words before the first number of a row come to a name."""
    return difflib.SequenceMatcher(None, _alike(re.split(r"\s(?=[^A-Za-z\s])", place["text"])[0]), _alike(row["name"])).ratio()


def _in_picture(value, row, seen) -> bool:
    """Whether the page's picture shows the same value at the height of this row of text."""
    plain, middle = re.sub(r"\s", "", value).casefold(), (row["top"] + row["bottom"]) / 2
    near = [form.casefold() for r in seen if r["top"] <= middle <= r["bottom"] for part in r["cells"]
            for form in (part, re.sub(r"\s", "", part))]
    return any(re.search(rf"(?<![\d.,]){re.escape(plain)}(?![\d.,])", part) for part in near)


def clean_row(row) -> dict:
    if not isinstance(row, dict) or not str(row.get("name") or "").strip() or row.get("value") in (None, ""):
        raise ReportError("each row needs a name and a value, as printed")
    text = lambda key: " ".join(str(row[key]).split())[:200] if row.get(key) not in (None, "") else None
    flag = text("flag")
    return {"name": text("name"), "value": text("value"), "unit": text("unit"), "range": text("range"),
            "flag": _FLAGS.get(flag.casefold()) if flag else None, "page": row["page"] if type(row.get("page")) is int else None}


def report_date(pages) -> str | None:
    """The day the sample was taken, if the report names exactly one and it can't be read in two ways."""
    days = set()
    for page in pages:
        for row in visual_rows(page):
            if label := _DATE_LABEL.search(row["text"]):
                days.add(_day(row["text"][label.end():]))
    return days.pop() if len(days) == 1 else None


def _day(text) -> str | None:
    if m := re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text):
        parts = m[1], m[2], m[3]
    elif m := re.search(r"\b(\d{1,2})\.? ?([A-Za-z]{3})[a-z]*\.?,? (\d{4})\b", text):
        parts = m[3], _MONTHS.get(m[2].casefold()), m[1]
    elif m := re.search(r"\b([A-Za-z]{3})[a-z]*\.? (\d{1,2}),? (\d{4})\b", text):
        parts = m[3], _MONTHS.get(m[1].casefold()), m[2]
    elif (m := re.search(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b", text)) and (int(m[1]) > 12 or int(m[2]) > 12 or m[1] == m[2]):
        parts = (m[3], m[2], m[1]) if int(m[1]) > 12 else (m[3], m[1], m[2])
    else:
        return None  # 03/04/2025 is March or April
    try:
        day = date(*(int(p) for p in parts))
    except (TypeError, ValueError):
        return None
    return day.isoformat() if day <= date.today() else None


# ---------------------------------------------------------------- draft, page, saving, undo

def folder(ref) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", str(ref or "")):
        raise ReportError("no report with that ref")
    return reports_dir() / f"lab-report-{ref}"


def load(ref) -> dict:
    try:
        return json.loads((folder(ref) / "draft.json").read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReportError("no report with that ref") from exc


def store(draft) -> None:
    place = folder(draft["ref"])
    for name, text in (("draft.json", json.dumps(draft, ensure_ascii=False)), ("check.html", page_html(draft, place))):
        part = place / (name + ".part")
        part.write_text(text, encoding="utf-8")
        os.replace(part, place / name)


def read(path: Path, rows=None) -> dict:
    """Read a report into a draft. The same file again starts its draft anew, but remembers what was saved from it."""
    if path.stat().st_size > MAX_BYTES:
        raise ReportError("the file is larger than 60 MB")
    suffix, ref = _suffix(path), sources.sha256_file(path)[:16]
    if not mac_available() and not rows:
        raise ReportError("reading a report needs a Mac, or the agent's own reading of it as rows")
    place = folder(ref)
    saved = load(ref) if (place / "draft.json").is_file() else {}
    if saved.get("saved"):
        return saved
    work = Path(tempfile.mkdtemp(prefix="lab-report-", dir=reports_dir()))
    try:
        original = work / ((sources._SAFE_NAME.sub("_", path.stem).strip("._")[:80] or "report") + suffix)
        shutil.copyfile(path, original)
        found = read_on_mac(original, work) if mac_available() else {"pages": [], "total": None}
        lines, unread = merge(found["pages"], rows)
        draft = {"ref": ref, "file": path.name, "original": original.name, "pages": [[p["page"], p["how"]] for p in found["pages"]],
                 "pages_left_out": max(0, (found.get("total") or 0) - len(found["pages"])), "date": report_date(found["pages"]),
                 "lines": lines, "unread": unread, "saved": []}
        shutil.rmtree(place, ignore_errors=True)
        os.replace(work, place)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return draft  # not stored yet: the caller first marks what the user's privacy settings hide


def resource(draft, line) -> dict:
    """The confirmed line as a hospital would have sent it. No code is added: which test is meant is the report's word."""
    sign, value, _ = _value(line)
    unit = {"unit": line["unit"]} if line.get("unit") else {}
    bounds = {k: {"value": v, **unit} for k, v in limits(line.get("range")).items()}
    return {"resourceType": "Observation", "id": f"{PREFIX}{draft['ref']}-{line['line']}", "status": "final",
            "category": [{"coding": [{"code": "laboratory"}]}], "code": {"text": line["name"]}, "effectiveDateTime": draft["date"],
            **({"valueString": line["value"]} if value is None else
               {"valueQuantity": {"value": value, **unit, **({"comparator": sign} if sign else {})}}),
            **({"referenceRange": [bounds or {"text": line["range"]}]} if line.get("range") else {}),
            **({"interpretation": [{"text": line["flag"]}]} if line.get("flag") else {}),
            "note": [{"text": f"Read from a report, page {line['page']}, and confirmed by the user"}]}


def shown(policy, draft, line) -> bool:
    """A line about a hidden subject is neither shown nor saved."""
    document = resource({**draft, "date": draft["date"] or "2000-01-01"}, line)
    system, code, name = fhir._concept(document["code"], loinc=True)
    row = {"category": fhir._category([document["code"]], Category.RECORDS).value, "raw_json": json.dumps(document), "name": name,
           "value_text": line["value"], "interpretation": line.get("flag"), "unit": line.get("unit"), "code": code, "code_system": system}
    return fhir.observation_visible(policy, row)


def _rows_of(vault, ref):
    return vault.execute("SELECT * FROM observation WHERE EXISTS (SELECT 1 FROM json_each(raw_json,'$._caduceus.resource_ids') "
                         "WHERE value LIKE ?)", (f"%{PREFIX}{ref}-%",)).fetchall()


def saved_count(vault, ref) -> int:
    return len(_rows_of(vault, ref))


def known(vault, draft, line) -> bool:
    """Whether another record already has this result: same name, day, value and unit."""
    _, value, _ = _value(line)
    if not draft["date"]:
        return False
    rows = vault.execute("SELECT name,value_num,value_text,unit,raw_json FROM observation WHERE substr(effective_at,1,10)=?", (draft["date"],))
    return any(fhir._normalized_name(r["name"]) == fhir._normalized_name(line["name"])
               and (r["value_num"] == value if value is not None else (r["value_text"] or "").casefold() == str(line["value"]).casefold())
               and fhir.same_unit(r["unit"]) == fhir.same_unit(line.get("unit"))
               and any(f"{PREFIX}{draft['ref']}-" not in i for i in fhir._resource_ids(json.loads(r["raw_json"])) or {""}) for r in rows)


def _clear(vault, ref) -> int:
    rows = _rows_of(vault, ref)
    for row in rows:
        for identity in sorted(i for i in fhir._resource_ids(json.loads(row["raw_json"])) if f"{PREFIX}{ref}-" in i):
            current = vault.execute("SELECT * FROM observation WHERE id=?", (row["id"],)).fetchone()
            if current is not None:
                fhir._withdraw_row(vault, "observation", current, identity)
    return len(rows)


def save(vault, draft, numbers) -> int:
    """Save exactly these lines of the report, replacing what an earlier confirmation saved from it."""
    chosen = [line for line in draft["lines"] if line["line"] in set(numbers)]
    source, _ = sources.store_source(vault, folder(draft["ref"]) / draft["original"], SourceKind.OTHER)
    with write_txn(vault):
        _clear(vault, draft["ref"])
    fhir.ingest(vault, {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": resource(draft, x)} for x in chosen]}, source.id)
    draft["saved"] = sorted(line["line"] for line in chosen)
    for line in chosen:
        line["checked"] = True
    store(draft)
    return len(_rows_of(vault, draft["ref"]))


def remove(vault, draft) -> int:
    """Undo: the results, the kept original and the check page go. Results that another record states too stay."""
    place = folder(draft["ref"])
    source = vault.execute("SELECT * FROM source_artifact WHERE sha256 LIKE ?", (draft["ref"] + "%",)).fetchone()
    with write_txn(vault):
        gone = _clear(vault, draft["ref"])
        if source is not None:
            vault.execute("UPDATE observation SET source_id=NULL WHERE source_id=?", (source["id"],))
            vault.execute("DELETE FROM source_artifact WHERE id=?", (source["id"],))
    if source is not None:
        from ..core.db import db_dir

        shutil.rmtree((db_dir(vault) / source["stored_path"]).parent, ignore_errors=True)
    shutil.rmtree(place, ignore_errors=True)
    return gone


def _size(picture: Path):
    with picture.open("rb") as stream:
        head = stream.read(24)
    return struct.unpack(">II", head[16:24])


def page_html(draft, place) -> str:
    """Each line of the report as a picture, and beside it what was read."""
    e, width, rows, sizes = html.escape, 860, [], {}
    for line in draft["lines"]:
        if line.get("hidden"):
            continue
        name, strip = f"page-{line['page']}.png", "<em>no picture</em>"
        if "top" in line and (place / name).is_file():
            wide, tall = sizes.setdefault(name, _size(place / name))
            full = width * tall / wide
            strip = (f"<div class='strip' style='height:{(line['bottom'] - line['top']) * full:.0f}px'>"
                     f"<img src='{name}' alt='' style='margin-top:-{line['top'] * full:.0f}px'></div>")
        what = " ".join(filter(None, (line["value"], line.get("unit"), f"({line['flag'].lower()})" if line.get("flag") else "")))
        other = line.get("other")
        note = "; ".join(line["why"]) + (f". The other reader has: {' '.join(filter(None, (other.get('name'), other['value'], other['unit'], other['range'])))}" if other else "")
        state = "saved" if line["line"] in draft["saved"] else "already in your records" if line.get("known") else "please check" if line["status"] == "check" else "read"
        rows.append(f"<section class='{line['status']}'><p class='page'>Line {line['line']}, page {line['page']}: {state}</p>{strip}"
                    f"<p><b>{e(line['name'])}</b>: {e(what)}{', range ' + e(line['range']) if line.get('range') else ''}</p>"
                    f"{f'<p class=note>{e(note)}</p>' if note else ''}</section>")
    unread = "".join(f"<li>Page {u['page']}: {e(u['text'])}</li>" for u in draft["unread"] if not u.get("hidden"))
    return ("<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            "<title>Check your lab report</title><style>body{font:16px/1.45 system-ui;margin:2rem auto;max-width:900px;padding:0 1rem;"
            "color:#1c1c1e;background:#fff}section{border:1px solid #ccc;border-radius:8px;padding:.6rem 1rem;margin:.8rem 0}"
            ".check{border-color:#c77700;background:#fff8ec}.strip{overflow-x:auto;overflow-y:hidden;max-width:100%;border:1px solid #ddd}"
            f".strip img{{width:{width}px;display:block}}.page,.note{{color:#555;font-size:.88rem;margin:.3rem 0}}p{{margin:.4rem 0}}</style>"
            f"<h1>Check your lab report</h1><p>{e(draft['file'])}, taken on {e(draft['date'] or 'an unknown day')}. Compare each picture with "
            "the line below it. Tell your agent which lines are wrong. Nothing is saved before you say yes.</p>"
            + "".join(rows) + (f"<h2>Not read</h2><ul>{unread}</ul>" if unread else "") + "</html>")
