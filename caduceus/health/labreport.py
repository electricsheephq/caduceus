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
from ..core.policy import Category, hidden_sensitive, text_visible
from . import fhir

OSASCRIPT, MAX_PAGES, MAX_BYTES, MAX_LINES = Path("/usr/bin/osascript"), 40, 60 << 20, 400
PREFIX = fhir.REPORT_PREFIX
_FLAGS = {"h": "High", "hh": "High", "high": "High", "↑": "High", "l": "Low", "ll": "Low", "low": "Low", "↓": "Low",
          "a": "Abnormal", "abnormal": "Abnormal", "*": "Abnormal"}
_NUM = r"(?:\d+(?:[.,]\d+)*|\.\d+)"
_WORD = (r"(?:(?:slightly|very|dark|pale|light|weakly|strongly|faintly|moderately)\s)?"
         r"(?:non[- ]?(?:reactive|detected)|not (?:detected|present|reactive|seen)|none (?:seen|detected|present)|negative|positive|detected|reactive|trace|normal|abnormal|absent|present"
         r"|small|moderate|large|few|many|rare|[1-4]\+|1:\d+|yellow|amber|straw|clear|cloudy|hazy|turbid)")
_VALUE = re.compile(rf"(?:(?P<sign>[<>≤≥]=?)\s?|(?P<minus>-))?(?P<num>{_NUM})(?:\(?(?P<glued>HH|LL|H|L|A|\*)\)?)?(?=\s|$)|(?P<word>{_WORD})(?=\s|$)", re.I)
_RANGE = re.compile(rf"\(?\s*(?:(?P<low>-?{_NUM})\s*(?:-|–|—|to)\s*(?P<high>-?{_NUM})|(?P<op><=?|>=?|≤|≥)\s*(?P<one>{_NUM}))\s*\)?(?=\s|$)")
_WORD_RANGE = re.compile(rf"{_WORD}(?:/{_WORD})?(?=\s|$)", re.I)
_UNIT = re.compile(r"(?:(?:[xX×]\s?)?10[\^*]?\d+/\S+|mL/min/1[.,]73\s?m\S{0,2}|% of total Hgb|[A-Za-zµμ]+/24\s?h(?:rs?|ours?)?|s/co ratio|\S+/\S+ creat\w*|[A-Za-zµμ%‰/][^\s<>]*)"
                   r"(?:\s\(calc\))?(?=\s|$)", re.I)
# A word after a number is a unit only if it looks like one: "in 3 months" is a sentence.
_KNOWN_UNIT = re.compile(r".*/.*[A-Za-zµμ].*|.*[%‰].*|fl|pg|ng|[µμu]?iu|u|sec(?:onds?|s)?|s|ratio|index|inr|mm|cm|[mk]?pa|mmhg|mosm|meq|mmol|[µμu]mol|g|mg|kg|"
                         r"titer|s/co|au|copies|log|score|units?", re.I)
_NO_UNIT = re.compile(rf"(?:^|/){_WORD}(?:/|$)|\bn/a\b", re.I)
_EARLIER = re.compile(rf"{_NUM}\s+\d{{1,2}}/\d{{1,2}}/\d{{2,4}}(?=\s|$)")  # the previous result, with its day
_LAB_CODE = re.compile(r"(?<!\S)0\d(?=\s|$)")  # "01": which laboratory did the test
_NAME_NUMBER = re.compile(r"25(?= OH\b)|\d[\d,]*-[A-Za-z]{2,}\S*", re.I)  # numbers that belong to a test's own name
_AFTER = {"b": r"1|2|6|12", "ca": r"125|19-9|15-3|27[.-]29", "omega": r"3|6"}
_NOT_A_NAME = re.compile(r"see|note|comment|tnp|qns|dnr|pending|cancell?ed|n/a|less|greater|than|above|below|not|none|unable|invalid|"
                         r"clotted|insufficient|rejected|lipa?emic|previous|prior|presumptive|sl|"
                         r"hemoly[sz]ed|[^A-Za-z0-9]+", re.I)
# "Collagen Type 1", "IgG Subclass 4", "CKD Stage 5": a small number behind these belongs to the name.
_NUMBERED = re.compile(r"\b(?:(?:sub|sero)?type|(?:sub)?class|stage|grade|group|day|week|trimester|(?<!rheumatoid )factor|interleukin|il|igf|hpv|hsv|htlv|cd|hour)$", re.I)
_CELLS = re.compile(r"(?:c[eé]l\w*)?/(?:[uµμ]l|mm3|mm³|cumm)", re.I)
_NOT_ESTABLISHED = re.compile(r"not estab(?:\.|lished)?(?=\s|$)", re.I)
# Words of the explanations that laboratories print under a result.
_EXPLAINS = re.compile(r"deficien|optimal|desirable|target|goal|\brisk|reference|\brange|diabet|borderline|therapeutic|interpret|should|"
                       r"consistent|suggest|cut-?off|critical|\blimit|previous|\bprev\b|\bold$|^normal$|vorwert|vorbefund|^last\b|\bof$|\bpanel\b|\bprofile\b|(?<!egfr )\bif\b|\bfor\b|\b(?:fe)?males?\b|\badults?\b|\bchildren\b|trimester|\bstage\b|tanner", re.I)
_NO_TEST = re.compile(r"\b(?:age|dob|born|birth|phone|tel|fax|page|patient|id|mrn|account|accession|address|street|zip|room|order|"
                      r"collected|received|reported|printed|date|(?<!thrombin )(?<!thromboplastin )(?<!bleeding )(?<!clotting )time|specimen|sample)\b", re.I)
_DATE_LABEL = re.compile(r"\b(?:collected|collection(?! volume)(?=\s*(?:date|time|:|on\b))|drawn|draw date|date of service|specimen date|sample date)\b", re.I)
# Whatever names a specimen other than blood. Where such a section begins and ends can't be read for sure, so from its first
# mention on the user says for each result what it is from.
_SPECIMENS = (("Urine", r"urin\w*|u/?a|orina|harn(?:status|befund|probe)?|24[- ]?h(?:ou)?rs? collection|(?:random|first|morning) void"), ("Cerebrospinal fluid", r"csf|cerebrospinal(?: fluid)?|liquor"),
              ("Stool", r"stool|fa?ec(?:es|al)|stuhl\w*"), ("Saliva", r"saliva\w*"), ("Semen", r"semen|seminal"), ("Sweat", r"sweat"),
              ("Body fluid", r"(?:synovial|pleural|peritoneal|pericardial|amniotic|joint|body|spinal|bal|lavage|cyst|drain\w*|wound|dialysis) fluid|"
                              r"ascit\w*|sputum|swab|smear|wound|abscess|drainage"))
_NOT_BLOOD = re.compile("|".join(rf"\b(?P<s{i}>{words})\b" for i, (_, words) in enumerate(_SPECIMENS)), re.I)
# Rows about the person and the order hold several days and numbers, too.
_ABOUT = re.compile(r"\b(?:dob|birth|born|received|reported|printed|collected|collection|drawn|issued|account|acct|age|sex|name(?=\s*:)|(?:last|first|full|middle) name|patient|physician|"
                    r"provider|doctor|page|phone|tel|fax|order|mrn|id|accession|fasting|report)\b", re.I)
# The only rows of a table that say nothing about the results around them: the names of its columns, and headings of blood panels.
_COLUMN_WORDS = frozenset("test tests name analyte component result results value values unit units reference ref range ranges interval intervals flag "
                          "flags lab status normal low high limits your standard in out of ergebnis einheit referenzbereich".split())
_PANEL_KINDS = frozenset("panel profile studies function count cbc chemistry hematology haematology electrolytes markers lipids vitamins hormones "
                         "serology immunology coagulation endocrinology differential minerals".split())
_PANEL_WORDS = _PANEL_KINDS | frozenset("comprehensive comp basic metabolic lipid complete blood general routine thyroid hepatic liver renal kidney iron "
                                        "vitamin tests test with w auto automated manual diff includes plt egfr reflex standard platelet platelets and plus tumor cardiac special clinical".split())
_HEADER = re.compile(r"\b(?:test|analyte|component|result|value|units?|range|reference|flag|current|ergebnis|einheit)\b", re.I)
_EARLIER_COLUMN = re.compile(r"\b(?:prev(?:ious)?|prior|last|earlier|historical?|history|baseline|old|before|trend|anterior|pr[eé]c[eé]dent|vorwert|vorbefund|result 2)\b", re.I)
# Half of "Non-Reactive" or "Not Detected" says the opposite of the whole, so such a word alone is always asked about.
_HALF = re.compile(r"reactive|detected|present|seen", re.I)
_PART = re.compile(r"(?:\W*\b(?:total|free|direct|indirect|fasting|random|absolute|percent|calculated|calc|serum|plasma)\b\W*)+", re.I)
_CONCENTRATION = re.compile(r"(?<!\S)(?:(?:[munpfkµμ]?(?:g|mol|eq|iu|u)|cells?|[km]|[x×]?10\S*)/(?:[dmuµμ]?l|mm3|hpf|lpf|hr?|min|kg)(?!\w)|(?:fl|pg|mmhg)$)", re.I)
_DAMAGED = re.compile(r"HEM|HMZ|LIP|ICT|QC|QNS|CAN|OLD|REP|CON", re.I)
_REMARK = re.compile(r"(?!CH|CL|ABN|POS|NEG|TNP|QNS|DNR)[A-Z][A-Z0-9]{1,2}")
_PATIENT = re.compile(r"(?:^|\bpatient(?:'s)? )name\s*:\s*([^:|]{3,60}?)(?=\s+\w+\s*:|\s+\w+ \w+\s*:|$)|\bpatient\s*:\s*([^:|]{3,60}?)(?=\s+\w+\s*:|$)", re.I)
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


BESIDE = " may belong to the name: "
ABOUT_IT = " may say something about this result: "  # both are followed by the row's words, which only the check page shows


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
    pieces = [(str(t), float(x), float(y), float(h), s) for t, x, y, h, s, *_ in page["lines"] if str(t).strip()]
    ends = {(str(p[0]), float(p[1]), float(p[2])): float(p[5]) for p in page["lines"] if len(p) > 5}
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
        out.append({"text": " ".join(" ".join(t for _, t, _ in cells).split()), "cells": [t for _, t, _ in cells], "left": cells[0][0],
                    "boxes": [(t, x, ends.get((t, x, y))) for x, t, y in cells],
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
    if "." in text or re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", text):
        return (fhir._number(float(text.replace(",", ""))), False) if text.count(".") <= 1 else (None, False)
    return (fhir._number(float(text.replace(",", "."))), False) if text.count(",") == 1 else (None, False)


def _split(text):
    """(name, value match, rest). The first thing in a row that is no part of a name has to be the value. If it is not a clean
    one ("SEE NOTE", "1.2.3"), there is none: what stands behind it is an earlier result or the normal range."""
    words = text.split()
    for i, word in enumerate(words):
        rest, before = " ".join(words[i:]), words[i - 1].casefold().strip("-") if i else ""
        if _NAME_NUMBER.match(rest) or (before in _AFTER and re.fullmatch(_AFTER[before], word)):
            continue
        name = " ".join(words[:i])
        if i and (match := _VALUE.match(rest)):
            return name, match, rest[match.end():].strip(" |")
        # A flag before the value; but "A" is part of a name there: "Vitamin A", "Lipoprotein (a)".
        bare = word.strip("()[]").casefold()
        flag = i and bare in _FLAGS and (bare != "a" or word != "A" and not before.endswith(("lipoprotein", "lp", "influenza"))) and _VALUE.match(" ".join(words[i + 1:]))
        if flag or not re.match(r"[A-Za-zµμα-ω(\[%#&/]", word) or _NOT_A_NAME.fullmatch(word.strip(":,.")):
            return name, None, rest
    return " ".join(words), None, ""


def parse_line(text: str, loose=False) -> dict | None:
    """Name, value, flag, unit and range of one row; None if any part of it can't be placed.

    *loose*: if name and value are clear, what can't be placed is kept as ``rest``, and the line has to be checked."""
    text = re.sub(r"([<>])\s*or\s*=\s*", r"\1=", " ".join(_LAB_CODE.sub(" ", str(text)).split()), flags=re.I)
    name, match, rest = _split(text)
    name = name.strip(" :.|")
    if not match or len(name) < 2 or not re.search(r"[A-Za-z]{2}|^p[Hh]$", name) or _NO_TEST.search(name) or (
            _RANGE.match(match.string) and not match["sign"]):  # the range of a line whose value was not seen
        return None
    found = {"name": name, "value": (match["sign"] or match["minus"] or "") + match["num"] if match["num"] else match["word"],
             "flag": _FLAGS.get((match["glued"] or "").casefold()), "unit": None, "range": None}
    while rest:
        word = rest.split(" ", 1)[0]
        if found["flag"] is None and word.strip("()[]").casefold() in _FLAGS:
            found["flag"], rest = _FLAGS[word.strip("()[]").casefold()], rest[len(word):]
        elif part := _EARLIER.match(rest):
            rest = rest[part.end():]
        elif found["range"] is None and (part := _RANGE.match(rest)):
            found["range"], rest = part[0].strip(), rest[part.end():]
        elif found["range"] is None and match["word"] and (part := _WORD_RANGE.match(rest)):
            found["range"], rest = part[0], rest[part.end():]
        elif found["range"] is None and (part := _NOT_ESTABLISHED.match(rest)):
            found["range"], rest = part[0], rest[part.end():]
        elif part := re.match(r"\(calc\)(?=\s|$)", rest):
            rest = rest[part.end():]
        elif found["unit"] is None and (part := _UNIT.match(rest)):
            found["unit"], rest = part[0].rstrip(".,"), rest[part.end():]
        elif found["unit"] and found["range"] and _REMARK.fullmatch(rest):  # the laboratory's letters, or "HEM"
            found["remark"], rest = rest, ""
        else:
            break
        rest = rest.strip(" |")
    if not rest and (found["unit"] or found["range"]):
        return found
    return {**found, "rest": rest} if loose else None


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
    match = re.fullmatch(rf"([<>≤≥]=?)?\s?(-?{_NUM})", str(line.get("value") or "").strip())
    if not match:
        return None, None, True
    return ({"≤": "<=", "≥": ">="}.get(match[1], match[1]), *number(match[2]))


POINT = "a point can mean thousands here"
COMMA = "a comma can mean a decimal point or thousands"


MISFIT = "this number does not fit the decimal sign the user named"
CHANGED = "it looked clear, and the decimal sign the user named changes it"


def doubts(line, flags_used=True) -> list[str]:
    """What speaks against a line. Once the user said which sign stands before the decimals, a number means one thing or doesn't fit."""
    out = _doubts(line, flags_used)
    if line.get("decimal"):
        out = [why for why in out if why not in (POINT, COMMA)] + ([MISFIT] if line.get("misfit") else []) + ([CHANGED] if line.get("changed") else [])
    return out


def _doubts(line, flags_used) -> list[str]:
    """What the report itself says against this reading: a lost decimal point or an "L" read as 1 rarely fits its range."""
    sign, value, sure = _value(line)
    out, bounds, flag, unit = [], limits(line.get("range")), line.get("flag"), line.get("unit") or ""
    name, printed = " ".join(str(line.get("name") or "").split()), str(line.get("value") or "").strip()
    if _split(name)[0] != name:
        out.append("something in the name is not part of a name")
    if name.endswith((",", "-", " and", " or")):
        out.append("the name may go on in the next row")
    if re.fullmatch(r"\d{1,2}", printed) and (_NUMBERED.search(name) or (
            len(printed) == len(bounds) == 1 and re.search(r"(?:^|\s)[A-Za-z]$", name))):
        out.append("this number may belong to the name")
    if _EXPLAINS.search(name):
        out.append("this may be an explanation, not a result")
    if unit and (not _KNOWN_UNIT.fullmatch(unit) or _NO_UNIT.search(unit)):
        out.append("unknown unit")
    if _PART.fullmatch(name):
        out.append("the name is only a part of a test's name")
    if _CONCENTRATION.search(name):
        out.append("the name holds a unit")
    if re.search(r"\d\s*[-–—]\s*\d|[<>≤≥]", unit):
        out.append("the unit holds a normal range")
    if _HALF.fullmatch(printed):
        out.append(f"“{printed}” can be the second half of “Non-{printed}” or “Not {printed}”")
    if not line.get("range") and (sign or value is None):
        out.append("this may be the normal range, not the result")
    elif not line.get("range") and not unit:
        out.append("neither a unit nor a normal range")
    if value is None:
        if bounds and printed.casefold() in ("small", "large"):
            out.append("this word may belong to the name")
        return [*out, POINT] if "." in re.sub(r"[^.]", "", printed)[1:] and re.fullmatch(rf"(?:[<>≤≥]=?)?\s?{_NUM}", printed) else (  # "1.234.567"
            out if re.fullmatch(_WORD, printed, re.I) else [*out, "the value is not a number"])
    # "250.000" and "1.250" can be thousands, unless another number of the line shows a point before decimals ("0.450", "4.5").
    # Without a unit "1.015" is a density or a pH, but not beside a whole number of 100 or more.
    numbers, grouped = re.findall(_NUM, f"{printed} {line.get('range') or ''}"), r"[1-9]\d{0,2}(?:\.\d{3})+"
    if any(re.fullmatch(grouped if unit or any(re.fullmatch(r"[1-9]\d{2,}", m) for m in numbers) else r"[1-9]\d{1,2}(?:\.\d{3})+", n) for n in numbers) and all(re.fullmatch(grouped, n) for n in numbers if "." in n):
        out.append(POINT)
    low, high = bounds.get("low"), bounds.get("high")
    if not sure or "," in str(line.get("range") or ""):  # also in a range that can't be read: "700,0-1.600,0"
        out.append(COMMA)
    if line.get("range") and not bounds and not _WORD_RANGE.fullmatch(line["range"]) and not _NOT_ESTABLISHED.fullmatch(line["range"]):
        out.append("the normal range could not be read")
    if bounds and not sign:
        above, below = high is not None and value > high, low is not None and value < low
        if flag == "High" and not above or flag == "Low" and not below:
            out.append(f"marked {flag.lower()}, but the value does not fit that")
        elif flags_used and flag is None and (above or below):
            out.append("outside the printed range, but not marked")
        if (high or 0) > 0 and value > high * 5 or (low or 0) > 0 and value < low / 5:
            out.append("far outside the printed range")
    if not unit:
        out.append("no unit")
    return out


# The doubts that a corrected name, unit or flag can settle while the value stays as it was read.
_SETTLED = ("the name may go on in the next row", "unknown unit", "outside the printed range, but not marked", "no unit")


def correct(line, new, flags_used) -> None:
    """Put the user's corrections into a line. What another reader or a neighbouring row said against it stays until the user has
    compared the line. So does every doubt about the value, unless the value itself was corrected: "yes, that is the normal
    range" must not turn that range into a result."""
    plain = lambda x: _value(x)[:2] if _value(x)[1] is not None else re.sub(r"[\W_]", "", str(x["value"] or "")).casefold()  # words; "Non Reactive" is "Non-Reactive"
    settled = doubts(line) if plain(new) != plain(line) else _SETTLED
    stays = [why for why in line["why"] if why not in settled and why not in ("corrected by the user", *_MEANING)  # these are asked anew
             and not (BESIDE in why and _alike(new["name"]) != _alike(line["name"])) and not (WHICH in why and "specimen" in new)]
    if "specimen" in new:
        line["specimen"] = new["specimen"]
    line.update({k: new[k] for k in ("name", "value", "unit", "range", "flag")})
    left = list(dict.fromkeys(stays + doubts(line, flags_used)))
    doubtful = any(why != "no unit" for why in left)  # then an earlier yes to this line doesn't cover it any more
    line.update(why=[*left, "corrected by the user"], status="check" if doubtful else "ok", recheck=doubtful)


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


WHICH = "it isn't known if this result is from blood or from another specimen. The report names one here or above: "


def without_words(why) -> str:
    """The reason without the words of another row: they can be the patient's name, so only the check page shows them."""
    for mark in (BESIDE, ABOUT_IT):
        if mark in why:
            return why.split(mark)[0] + mark + "the user can see it on the check page"
    return why


def asks_specimen(line) -> bool:
    """Whether the user still has to say what a result is from. A mere "checked" doesn't answer that."""
    return any(why.startswith(WHICH) for why in line["why"])


_MEANING = (POINT, COMMA, MISFIT)


def asks_decimal(line) -> bool:
    """Whether the user still has to say what "250.000" or "1,250" means. That it is printed so doesn't answer that."""
    return any(why in _MEANING for why in line["why"])


def waits_for_decimal(line, lines) -> bool:
    """Whether a line has to wait for the answer, although it doesn't ask itself: "6.500" without a unit, beside a line that asks."""
    return asks_decimal(line) or not line.get("decimal") and any(asks_decimal(x) for x in lines) and any(
        re.fullmatch(r"[1-9]\d{0,2}(?:[.,]\d{3})+", n) for n in re.findall(_NUM, f"{line['value']} {line.get('range') or ''}"))


def _plain_number(text, sign) -> str | None:
    """"250000" for "250.000" if the comma stands before the decimals; None if the number doesn't fit that ("5,4" with a point)."""
    group = "," if sign == "." else "."
    if not re.fullmatch(rf"[1-9]\d{{0,2}}(?:{re.escape(group)}\d{{3}})+(?:{re.escape(sign)}\d+)?|\d*(?:{re.escape(sign)}\d+)?", text):
        return None
    plain = text.replace(group, "").replace(sign, ".")
    return plain.rstrip("0").rstrip(".") if plain != text and re.fullmatch(r"\d{1,3}\.\d{3}", plain) else plain  # "1,250" as "1.250" would mislead again


def set_decimal(line, sign, flags_used) -> None:
    """Work out value and range from what is printed (or was typed in as printed), for this *sign* before the decimals; None takes
    that back. Always from the printed form, so that a second answer or a correction never builds on an earlier conversion."""
    value, span = line.get("printed") or (line["value"], line.get("range"))
    numbers = re.findall(_NUM, f"{value} {span or ''}") if sign and re.fullmatch(rf"(?:[<>≤≥]=?)?\s?-?{_NUM}", str(value).strip()) else []
    if not line.get("unit") and numbers and all(re.fullmatch(r"1\.0[0-6]\d", n) for n in numbers):
        numbers = []  # a density, "1.015", is printed with a point everywhere
    misfit = any(_plain_number(n, sign) is None for n in numbers)
    clear = lambda text: re.sub(_NUM, lambda n: _plain_number(n[0], sign), text) if text and numbers and not misfit else text
    now = {"value": clear(value), "range": clear(span), "decimal": sign, "misfit": misfit, "printed": [value, span]}
    asked = {POINT, COMMA} & set(_doubts({**line, "value": value, "range": span}, flags_used))
    now["changed"] = not asked and (now["value"], now["range"]) != (value, span)
    if all(line.get(k) == v for k, v in now.items()):
        return
    before, same = doubts(line, flags_used), (line["value"], line.get("range")) == (now["value"], now["range"])
    line.update(now)
    if same and doubts(line, flags_used) == before:
        return  # a line that no sign changes keeps its state
    left = list(dict.fromkeys([why for why in line["why"] if why not in (*before, *_MEANING)] + doubts(line, flags_used)))
    doubtful = any(why not in ("no unit", "corrected by the user") for why in left)
    line.update(why=left, status="check" if doubtful else "ok", recheck=doubtful)


def specimen_of(text) -> str | None:
    """"Urine" for "random urine"; None for blood; an error for two answers in one or for none."""
    said = {_SPECIMENS[int(m.lastgroup[1:])][0] for m in _NOT_BLOOD.finditer(str(text))}
    said |= {None} if re.search(r"\b(?:blood|serum|plasma|capillary|venous)\b", str(text), re.I) else set()
    said |= {"Other body fluid or tissue"} if re.search(r"\b(?:other|bone marrow|tissue|biopsy)\b", str(text), re.I) else set()
    if len(said) != 1:
        raise ReportError("specimen must be one of blood, urine, stool, saliva, cerebrospinal fluid, another body fluid, or other")
    return said.pop()


def _middle(row) -> float:
    return (row["top"] + row["bottom"]) / 2


def _same_height(row, rows):
    """The row of the picture that stands at the height of *row*, or None."""
    near = min(rows, key=lambda r: abs(_middle(r) - _middle(row)), default=None)
    return near if near and row["top"] < _middle(near) < row["bottom"] else None


# A row of column titles names the test or its value, and the unit or range: "Report Status: Final" does not.
_TITLES = (re.compile(r"\b(?:tests?|analytes?|components?|results?|values?|untersuchung|parameter|ergebnis|wert)\b", re.I),
           re.compile(r"\b(?:units?|reference|ranges?|intervals?|flags?|einheit|referenzbereich|normbereich)\b", re.I))


def _kind(text) -> str | None:
    """"columns" for a row of column titles, "panel" for the heading of a blood panel: the only rows without a result that say
    nothing about the results around them. None for every other row."""
    plain = re.sub(r"\(\d+\)", "", text)
    words = re.findall(r"[^\W\d_]+", plain.casefold())
    if re.search(r"\d", plain) or not words:
        return None
    if len(words) > 1 and _COLUMN_WORDS.issuperset(words):
        return "columns"
    return "panel" if _PANEL_WORDS.issuperset(words) and not _PANEL_KINDS.isdisjoint(words) else None


def _around(rows, lines, pitch) -> list[list[str]]:
    """The rows inside the table that aren't results and could change what a result means: "Direct" below "Bilirubin", "Free" below
    a heading "Testosterone", "Specimen hemolyzed". Such a row concerns the line above it and all lines below it up to a blood panel;
    column titles in between change nothing."""
    why = [[] for _ in rows]
    hits = [i for i, line in enumerate(lines) if line]
    if not hits:
        return why
    near = lambda a, b: abs(_middle(rows[a]) - _middle(rows[b])) < pitch * 1.6
    first, last, open_row = hits[0], hits[-1], None
    start = first
    while start and near(start - 1, start):  # the row above the first result, or above the column titles
        start -= 1
        if _kind(rows[start]["text"]) != "columns":
            break
    for i in range(min(len(rows), last + 2)):
        text = rows[i]["text"]
        titles = i < first and _TITLES[0].search(text) and _TITLES[1].search(text)  # with other words in it, at any height
        if i < start and not titles:
            continue  # the letterhead
        said = lambda side: f"the row {side}{BESIDE if len(text.split()) <= 4 and not text.endswith('.') else ABOUT_IT}{text}"
        if lines[i]:
            if open_row:
                why[i].append(open_row[0] if i == open_row[1] + 1 else open_row[0].replace("the row above", "a row further up"))
                open_row = None if open_row[2] else open_row
        elif _kind(text) == "columns":
            continue
        elif _kind(text) or i + 1 < len(rows) and lines[i + 1] and _alike(text) == _alike(lines[i + 1]["name"]) or len(text.split()) <= 5 and _NOT_BLOOD.search(text):  # below the latter every line asks for its specimen
            open_row = None
        elif i < first and not titles and (_ABOUT.search(text) or len(text.split()) > 6 or not re.search(r"[A-Za-z]{3}", _DAYLIKE.sub("", text))
                                           ) or i < first and text.endswith("."):
            continue  # about the person or the order, or a sentence
        elif i > last and (not near(i, last) or re.match(r"performed (?:at|by)\b|page\b", text, re.I)):
            continue  # the footer
        else:
            if i and lines[i - 1]:
                why[i - 1].append(said("below"))
            open_row = (said("above"), i, _looks_like_a_result(text))  # an unread result concerns only its neighbours
    return why


def _lists_earlier(rows, lines) -> bool:
    """Whether a page shows earlier results, too: two days or a word such as "Previous" in a header, or a result with two values."""
    limits_apart = any(re.search(r"\blow\b.*\bhigh\b", row["text"], re.I) for row, line in zip(rows, lines) if not line)  # the range in two columns
    about = False
    for row, line in zip(rows, lines):
        text, words = row["text"], len(row["text"].split())
        days = len(set(_DAYLIKE.findall(text)))
        if line or days < 2 and _looks_like_a_result(text):
            values = 0
            for cell in (cell.strip() for cell, *_ in row["boxes"][1:]):
                if _RANGE.fullmatch(cell) and not re.fullmatch(_NUM, cell):
                    break  # an order number can stand behind the range
                values += bool(re.fullmatch(rf"(?!0\d$){_NUM}(?:\s?(?:HH|LL|H|L|A|\*))?", cell))
            if values > (3 if limits_apart else 1) or not line and re.search(rf"\s(?!0\d\s){_NUM}\s+(?!0\d\s){_NUM}\s+[A-Za-zµμ%]\S*/", text):
                return True
        elif words <= 8 and _HEADER.search(text) and _EARLIER_COLUMN.search(text) and not text.rstrip().endswith((".", ";")):
            return True  # before the next question: "Test Name | Current | Previous"
        elif _ABOUT.search(text):
            about = not days  # "Collected Received Reported", with the days in the row below
            continue
        elif words <= 8 and not text.rstrip().endswith((".", ";")) and (
                days > 1 and not about or words <= 3 and _EARLIER_COLUMN.match(text)):
            return True
        about = False  # only the row right below the labels holds their days
    return False


def _columns(rows, lines) -> list[list[str]]:
    """What speaks against the place of each value on the page: another column than the others, or two tables side by side."""
    places, why = [], [[] for _ in rows]
    for row, line in zip(rows, lines):
        printed = re.sub(r"\s", "", line["value"]).casefold() if line else None
        places.append(next((i for i, (text, *_) in enumerate(row["boxes"]) if i and re.sub(r"\s", "", text).casefold().startswith(printed)), None)
                      if line else None)
    known = [rows[i]["boxes"][place] for i, place in enumerate(places) if place is not None]
    left, right = (statistics.median(edge) if len(edge) > 2 else None for edge in ([b[1] for b in known], [b[2] for b in known if b[2] is not None]))
    for i, (row, place) in enumerate(zip(rows, places)):
        if place is None:
            if lines[i] and any(lines[i]["value"] in text.split() and re.match(r"[A-Za-z]{3}", text) for text, *_ in row["boxes"][1:]):
                why[i].append("its name is made of parts that stand far apart")  # "Triglycerides | Sodium 140 mmol/L"
            continue
        boxes = row["boxes"]
        _, start, end = boxes[place]
        if left is not None and abs(start - left) > 0.06 and (end is None or right is None or abs(end - right) > 0.06):
            why[i].append("the value stands in another column than the others")
        if any(stop is not None and begin - stop > 0.025 for (_, _, stop), (_, begin, _) in zip(boxes[:place], boxes[1:place])):
            why[i].append("its name is made of parts that stand far apart")
    return why


def read_as(page) -> dict:
    """A scan with a stamp or a page number as its only text is a picture: the text holds no result, but the picture does."""
    if page["how"] != "text" or "seen" not in page:
        return page
    picture = {"page": page["page"], "how": "picture", "lines": page["seen"]}
    results = lambda p: sum(_line_of(row, p["how"]) is not None for row in visual_rows(p))
    return page if results(page) or not results(picture) else picture


def merge(pages, rows=None) -> tuple[list[dict], list[dict]]:
    """All lines of the report, each with ``status`` ok or check and the reasons, and the rows that could not be placed."""
    lines, unread, places, other_specimen, earlier = [], [], [], None, False
    for page in pages:
        rows_here = visual_rows(page)
        if page["how"] == "picture":
            rows_here = [{**row, "text": _tidy(row["text"])} for row in rows_here]
        places += [(page["page"], row) for row in rows_here]
        seen = visual_rows({"how": "picture", "lines": page["seen"]}) if "seen" in page else None
        found = [(row, _line_of(row, page["how"])) for row in rows_here]
        found = [(row, None if line and _COLUMN_WORDS.issuperset(line["name"].casefold().split()) else line) for row, line in found]  # "Result 2"
        told = [line for _, line in found]
        hits = [i for i, (_, line) in enumerate(found) if line]
        where = [_middle(row) for row in rows_here]
        pitch = statistics.median(b - a for a, b in zip(where, where[1:])) if len(where) > 1 else 0
        # A scan's text layer can lack a row that the picture shows, such as a remark or a heading: those rows count as well.
        beside = [_same_height(row, seen) for row in rows_here] if seen is not None else []
        only_seen = [row for row in seen or () if not any(b is row for b in beside)]
        order = [*zip(rows_here, told, range(len(rows_here))), *((row, _line_of(row, "picture"), None) for row in only_seen)]
        if only_seen:
            order.sort(key=lambda entry: _middle(entry[0]))
        around = {i: why for (_, _, i), why in zip(order, _around([row for row, *_ in order], [line for _, line, _ in order], pitch or 1))}
        looked = rows_here if seen is None else [*rows_here, *seen]
        earlier = earlier or _lists_earlier(looked, [*told, *[_line_of(row, "picture") for row in seen or ()]])
        if seen is None:
            against = _columns(rows_here, told)
        else:  # a PDF's text says little about columns; its picture does
            shown_rows = [row or {"text": here["text"], "boxes": []} for row, here in zip(beside, rows_here)]
            against = _columns(shown_rows, told)
            for row in only_seen:  # a result that only the picture has
                if _line_of(row, "picture"):
                    unread.append({"page": page["page"], "text": row["text"]})
        for row, line, i in order:
            also = "" if i is None or seen is None or not beside[i] else beside[i]["text"]
            # The line that names a specimen asks as well, in its name or beside it. But there, "UA" is the unit "U/L", misread.
            texts = (line["name"], *(re.sub(r"\bu/?a\b", "", text, flags=re.I) for text in (row["text"], also))) if line else (row["text"], also)
            named = next(filter(None, map(_NOT_BLOOD.search, texts)), None)
            if not other_specimen and named:
                other_specimen = _SPECIMENS[int(named.lastgroup[1:])][0]  # its row can hold a name or a diagnosis: only the page shows it
            if line and i is not None:
                lines.append({**line, "page": page["page"], "top": row["top"], "bottom": row["bottom"],
                              "read": "text" if page["how"] == "text" else "mac",
                              "unlike": seen is not None and _unlike(line, row, seen), "layout": against[i]})
                if other_specimen:
                    lines[-1]["layout"].append(WHICH + other_specimen.lower())
                lines[-1]["beside"] = around[i]
            if not line and i is not None and (_looks_like_a_result(row["text"]) or (hits and hits[0] < i < hits[-1] and re.search(r"\d", row["text"]))):
                unread.append({"page": page["page"], "text": row["text"]})
        if not hits:
            unread.append({"page": page["page"], "text": "(no result found on this page)"})
    left = [clean_row(row) for row in rows or []]
    for line in lines:
        other = next((r for r in left if _alike(r["name"]) == _alike(line["name"]) and r.get("page") in (None, line["page"])), None)
        if other is not None:
            left.remove(other)
            parts = ("value", "unit", "range", "flag")
            if "specimen" in other:
                line["specimen"] = other["specimen"]
            if line["read"] == "text":  # the PDF's own letters stay
                if _differences(line, other):
                    line["other"] = {k: other[k] for k in parts}
                continue
            line["mac_name"], line["name"] = line["name"], other["name"]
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
            lines.append({**row, **spot, "read": "agent", "mac_name": place["text"]})  # its words count for hiding
        else:  # the Mac saw this row, but misread its name
            mine.update({**row, **spot, "read": "agent", "other": {k: mine[k] for k in ("name", "value", "unit", "range", "flag")}})
            mine.pop("rest", None)
    lines.sort(key=lambda x: (x["page"], x.get("top", 2)))
    for line in lines:
        if "specimen" in line and not any(WHICH in why for why in line.get("layout", ())):  # only the agent saw the heading
            line.setdefault("layout", []).append(WHICH + (line["specimen"] or "blood").lower())
        elif line["read"] == "agent" and other_specimen and not any(WHICH in why for why in line.get("layout", ())):
            line.setdefault("layout", []).append(WHICH + other_specimen.lower())
        if earlier:
            line.setdefault("layout", []).append("the file also lists earlier results, and this value may be one of them")
    flags_used = any(line.get("flag") for line in lines)
    names = [_alike(line["name"]) for line in lines]
    remarks = [line.get("remark") for line in lines]
    for n, line in enumerate(lines, 1):
        why = doubts(line, flags_used)
        if rest := line.pop("rest", None):
            why.insert(0, f"not understood: {rest}")
        if (remark := line.pop("remark", None)) and (_DAMAGED.fullmatch(remark) or remarks.count(remark) < min(3, len(lines))):  # its own letters stand on many lines
            why.insert(0, f"not understood: {remark}")
        why += line.pop("beside", []) + line.pop("layout", [])
        if unlike := line.pop("unlike", None):
            why.insert(0, "the text in the PDF and its picture differ: " + unlike)
        if line.get("other"):
            why.insert(0, "the two readers differ: " + (", ".join(_differences(line, {"name": line["name"], **line["other"]})) or "rest of the line"))
        elif line["read"] in ("mac", "agent"):
            why.insert(0, "read by one reader only")
        if names.count(_alike(line["name"])) > 1:
            why.append("this name is on the report more than once")
        line.update(line=n, why=why, status="check" if [w for w in why if w != "no unit"] else "ok")
    return lines, unread


def _tidy(text) -> str:
    """What this Mac often makes of a unit or an edge in a blurred photo. Digits and decimal points are never touched."""
    text = re.sub(r"[^\x20-\x7eµμ×°²³‰≤≥–—↑↓]", "", text)
    text = re.sub(r"\b10\s?[°~/*]\s?(\d+)\s?/\s?(\S)", r"10^\1/\2", text)
    text = re.sub(r"\b(m?mo)\s?[1iI|]\s?/\s?[L1]\.?(?=\s|$)", r"\1l/L", text)
    text = re.sub(r"\b([mnpu]?g)\s?/\s?d\s?[Ll1It]\.?(?=\s|$)", r"\1/dL", text)
    return re.sub(r"(?<=\s)[U0]/[L1]\.?(?=\s)", "U/L", text)


def _likeness(place, row) -> float:
    """How close the words before the first number of a row come to a name."""
    return difflib.SequenceMatcher(None, _alike(_split(place["text"])[0]), _alike(row["name"])).ratio()


def _line_of(row, how):
    """A picture's columns show which part is the value; in a PDF's text a range or a known unit has to."""
    line = parse_line(row["text"], loose=True)
    if not line or "rest" not in line or (how == "picture" and len(row["cells"]) > 2):
        return line
    return line if how == "text" and (line["range"] or _KNOWN_UNIT.fullmatch(line["unit"] or "")) else None


def _looks_like_a_result(text) -> bool:
    words = text.split()
    return not _DATE_LABEL.search(text) and any(_RANGE.match(" ".join(words[i:])) or re.search(r"[A-Za-z%]/[A-Za-z]|%$", word) and
                                                _KNOWN_UNIT.fullmatch(word) or re.fullmatch(_WORD, word, re.I) for i, word in enumerate(words) if i)


def _unlike(line, row, seen) -> str | None:
    """In what the picture of the page differs from the PDF's own text at the same height."""
    middle = (row["top"] + row["bottom"]) / 2
    near = min(seen, key=lambda r: abs((r["top"] + r["bottom"]) / 2 - middle), default=None)
    other = near and row["top"] < (near["top"] + near["bottom"]) / 2 < row["bottom"] and parse_line(_tidy(near["text"]), loose=True)
    if not other:
        return "the picture is not readable there"
    # In small print some letters look alike, and a "%" is often not seen. That is no difference; digits, signs and points are.
    unit = lambda text: re.sub(r"[^a-zµμ0-9/]", "", str(text or "").casefold().translate(str.maketrans("li|", "111")))
    parts = [p for p in _differences(line, other)
             if not (p == "unit" and (unit(line["unit"]) == unit(other["unit"]) or not _KNOWN_UNIT.fullmatch(other["unit"] or "")))
             and not (p == "name" and _same_name(line["name"], other["name"]))]
    return ", ".join(parts) or None


def _same_name(one, two) -> bool:
    """Word by word, with one misread letter inside a long word: never "HDL" for "LDL", "T3" for "T4" or "Hepatitis A" for "B"."""
    one, two = (re.findall(r"[^\W_]+", str(name).casefold()) for name in (one, two))

    def same(a, b):
        shape = lambda word: re.sub("r[rn1]|m", "n", _alike(word))  # "rr", "rn" and "ri" look like "n" in small print
        if _alike(a) == _alike(b):
            return True
        if min(len(a), len(b)) < 6 or re.search(r"\d", a) or a[0] + a[-1] != b[0] + b[-1]:
            return False
        return shape(a) == shape(b) or len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1

    return len(one) == len(two) and all(map(same, one, two))


def clean_row(row) -> dict:
    if not isinstance(row, dict) or not str(row.get("name") or "").strip() or row.get("value") in (None, ""):
        raise ReportError("each row needs a name and a value, as printed")
    text = lambda key: " ".join(str(row[key]).split())[:200] if row.get(key) not in (None, "") else None
    flag = text("flag")
    if flag and flag.casefold() not in _FLAGS:
        flag = next((k for k in ("high", "low") if re.search(rf"\b{k}\b", flag, re.I)), None) or (
            "abnormal" if re.search(r"crit|panic|alert|abn", flag, re.I) else flag)
        if flag not in _FLAGS:
            raise ReportError("flag must be high, low or abnormal, or left out")
    return {"name": text("name"), "value": text("value"), "unit": text("unit"), "range": text("range"),
            "flag": _FLAGS.get(flag.casefold()) if flag else None, "page": row["page"] if type(row.get("page")) is int else None,
            **({"specimen": specimen_of(row["specimen"])} if row.get("specimen") not in (None, "") else {})}


def report_people(pages) -> int:
    """How many different people stand behind "Patient" or "Name:". "EXAMPLE, JANE" and "Jane M. Example" are one."""
    people = []
    for page in pages:
        for row in visual_rows(page):
            for text in (row["text"], *row["cells"]):
                for match in _PATIENT.finditer(text):
                    words = {w for w in re.findall(r"[^\W\d_]+", (match[1] or match[2]).casefold()) if len(w) > 2}
                    if words and not any(words <= known or known <= words for known in people):
                        people.append(words)
    return len(people)


_DAYLIKE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b|\b\d{1,2}\.? ?[A-Za-z]{3,9}\.?,? \d{4}\b|\b[A-Za-z]{3,9}\.? \d{1,2},? \d{4}\b")


def _readings(text) -> set[str]:
    """The days that "03/04/2025" or "03/14/25" can mean."""
    part = re.fullmatch(r"(\d{1,2})[/.](\d{1,2})[/.](\d{2}|\d{4})", text or "")
    if not part:
        return set()
    a, b, year = int(part[1]), int(part[2]), part[3] if len(part[3]) == 4 else f"20{part[3]}"
    return {f"{year}-{m:02d}-{d:02d}" for m, d in ((a, b), (b, a)) if m <= 12 and d <= 31}


def report_days(pages) -> set[str | None]:
    """Every day behind "Collected" and the like. One that can be read in two ways stays as printed; None is a label without a day."""
    days = set()
    for page in pages:
        for row in visual_rows(page):
            for label in _DATE_LABEL.finditer(row["text"]):
                own = re.split(r"(?<![A-Za-z])(?!(?:" + "|".join(_MONTHS) + r")|date|time|on\b)[A-Za-z]{3,}", row["text"][label.end():], maxsplit=1, flags=re.I)[0]
                days |= {_day(day) or day for day in _DAYLIKE.findall(own)} or {_day(own)}  # up to the next label: "Received" has its own day
    return {day for day in days if not (_readings(day) & days - {day})}  # "03/04/2025" beside "March 4, 2025" is that day


def report_date(pages) -> str | None:
    """The day the sample was taken, if the report names exactly one, and a PDF's picture shows no other than its text."""
    days = report_days(pages)
    pictured = report_days([{"how": "picture", "lines": p["seen"]} for p in pages if "seen" in p])
    sure = lambda found: {day for day in found if day and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and _day(day)}  # small print can be unreadable
    return next(iter(days)) if len(days) == 1 and days == sure(days) and sure(pictured) <= days else None


def _day(text) -> str | None:
    month = r"([A-Za-z]{3})[a-z]*\.?"
    m = min((m for p in (r"\b(?P<y>\d{4})-(?P<m>\d{2})-(?P<d>\d{2})\b", rf"\b(?P<d>\d{{1,2}})\.? ?(?P<name>{month}),? (?P<y>\d{{4}})\b",
                         rf"\b(?P<name>{month}) (?P<d>\d{{1,2}}),? (?P<y>\d{{4}})\b", r"\b(?P<a>\d{1,2})[/.](?P<b>\d{1,2})[/.](?P<y>\d{4})\b")
             if (m := re.search(p, text))), key=lambda m: m.start(), default=None)
    if m is None:
        return None
    part = m.groupdict()
    if "a" in part:
        a, b = int(part["a"]), int(part["b"])
        if a <= 12 and b <= 12 and a != b:
            return None  # 03/04/2025 is March or April
        part["m"], part["d"] = (b, a) if a > 12 else (a, b)
    elif "name" in part:
        part["m"] = _MONTHS.get(part["name"][:3].casefold())
    try:
        day = date(int(part["y"]), int(part["m"]), int(part["d"]))
    except (TypeError, ValueError):
        return None
    return day.isoformat() if day <= date.today() else None


# ---------------------------------------------------------------- draft, page, saving, undo

def folder(ref) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", str(ref or "")):
        raise ReportError("no report with that ref")
    return reports_dir() / f"lab-report-{ref}"


def has_draft(ref) -> bool:
    return (folder(ref) / "draft.json").is_file()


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


def ref_of(path: Path) -> str:
    if path.stat().st_size > MAX_BYTES:
        raise ReportError("the file is larger than 60 MB")
    _suffix(path)
    return sources.sha256_file(path)[:16]


def read(path: Path, rows=None) -> dict:
    """Read a report into a new draft."""
    suffix, digest = _suffix(path), sources.sha256_file(path)
    if not mac_available() and not rows:
        if suffix == ".pdf":  # the agent's own PDF tools can send it to an online service
            raise ReportError("a PDF can only be read on a Mac. Don't open it yourself: ask the user for a photo or screenshot of the page")
        raise ReportError("this computer is not a Mac, so only your model can read this picture. Look at it yourself (vision_analyze reads "
                          "the path), copy every result exactly as printed, with specimen if a heading names urine or the like, then call again with the same path and rows. If you can't see it, tell the user; a JPEG or PNG may help")
    place = folder(digest[:16])
    work = Path(tempfile.mkdtemp(prefix="lab-report-", dir=reports_dir()))
    try:
        original = work / ((sources._SAFE_NAME.sub("_", path.stem).strip("._")[:80] or "report") + suffix)
        shutil.copyfile(path, original)
        found = read_on_mac(original, work) if mac_available() else {"pages": [], "total": None}
        found["pages"] = [read_as(page) for page in found["pages"]]
        lines, unread = merge(found["pages"], rows)
        days = sorted(day for day in report_days(found["pages"]) if day)
        for many, why in ((len(days) > 1, "the file names more than one day of collection, and it isn't known which this result has"),
                          (report_people(found["pages"]) > 1, "the file names more than one patient")):
            for line in lines if many else ():
                line.update(status="check", why=[why, *line["why"]])
        draft = {"ref": digest[:16], "sha256": digest, "file": path.name, "original": original.name,
                 "pages": [[p["page"], p["how"]] for p in found["pages"]],
                 "pages_left_out": max(0, (found.get("total") or 0) - len(found["pages"])), "date": report_date(found["pages"]), "days": days,
                 "lines": lines[:MAX_LINES], "lines_left_out": max(0, len(lines) - MAX_LINES), "unread": unread, "saved": [],
                 "words": [[p["page"], _words(p)] for p in found["pages"]]}
        (work / "draft.json").write_text(json.dumps(draft, ensure_ascii=False), encoding="utf-8")
        old = work.with_name(work.name + "-old")
        if place.exists():
            os.replace(place, old)
        os.replace(work, place)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return draft


def resource(draft, line) -> dict:
    """The confirmed line as a hospital would have sent it. No code is added: which test is meant is the report's word."""
    sign, value, _ = _value(line)
    unit = {"unit": line["unit"]} if line.get("unit") else {}
    bounds = {k: {"value": v, **unit} for k, v in limits(line.get("range")).items()}
    return {"resourceType": "Observation", "id": f"{PREFIX}{draft['ref']}-{line['line']}", "status": "final",
            "category": [{"coding": [{"code": "laboratory"}]}], "code": {"text": line["name"]}, "effectiveDateTime": draft["date"],
            **({"valueString": line["value"] + (f" {line['unit']}" if ":" in line["value"] and line.get("unit") else "")} if value is None else
               {"valueQuantity": {"value": value, **unit, **({"comparator": sign} if sign else {})}}),
            **({"referenceRange": [bounds or {"text": line["range"]}]} if line.get("range") else {}),
            **({"interpretation": [{"text": line["flag"]}]} if line.get("flag") else {}),
            **({"specimen": {"display": line["specimen"]}} if line.get("specimen") else {}),
            "note": [{"text": f"Read from a report, page {line['page']}, and confirmed by the user"}]}


def _words(page) -> list[str]:
    """All rows of a page, also headings and remarks, as the text and the picture give them, and all of it in one: a word can go
    on in the next row."""
    looks = [page, *([{"how": "picture", "lines": page["seen"]}] if "seen" in page else [])]
    rows = [[row["text"] for row in visual_rows(look)] for look in looks]
    return [text for look in rows for text in (*look, " ".join(look))]


def private_pages(policy, draft) -> list[int]:
    """The pages that can show a hidden subject. The Mac may misread such a word in a photo, so with hidden subjects no photo is shown in full."""
    if not hidden_sensitive(policy):
        return []
    how = dict(draft["pages"])
    return sorted({n for n, texts in draft["words"] if how.get(n) == "picture" or not text_visible(policy, *texts)}
                  | {x["page"] for k in ("lines", "unread") for x in draft[k] if x.get("hidden")})


def shown(policy, draft, line) -> bool:
    """A line about a hidden subject is neither shown nor saved. Each reader's own words count: one may have misread the name."""
    other = line.get("other") or {}
    if not text_visible(policy, *(str(t) for t in (line["name"], line.get("mac_name"), *line["why"], *other.values()) if t)):
        return False
    document = resource({**draft, "date": draft["date"] or "2000-01-01"}, line)
    system, code, name = fhir._concept(document["code"], loinc=True)
    row = {"category": fhir._category([document["code"]], Category.RECORDS).value, "raw_json": json.dumps(document), "name": name,
           "value_text": line["value"], "interpretation": line.get("flag"), "unit": line.get("unit"), "code": code, "code_system": system}
    return fhir.observation_visible(policy, row)


def _rows_of(vault, ref):
    return vault.execute("SELECT * FROM observation WHERE EXISTS (SELECT 1 FROM json_each(raw_json,'$._caduceus.resource_ids') "
                         "WHERE value LIKE ?)", (f"%{PREFIX}{ref}-%",)).fetchall()


def _plain(number, text):
    """"<0.40" and "<0.4" are the same result."""
    match = re.fullmatch(r"([<>]=?)\s*(\d+(?:\.\d+)?)", (text or "").strip())
    return (match[1], float(match[2])) if match else (number, (text or "").strip().casefold())


def saved_count(vault, ref) -> int:
    return len(_rows_of(vault, ref))


def known(vault, draft, line) -> bool:
    """Whether another record already has this result: same name, day, value and unit."""
    if not draft["date"]:
        return False
    document = resource(draft, line)
    system, code, name = fhir._concept(document["code"], loinc=True)
    number, text, unit = fhir._observation_value(document)
    key = fhir._observation_key(system, code, draft["date"], number, text, unit, False, name)
    if vault.execute("SELECT 1 FROM observation, json_each(raw_json,'$._caduceus.superseded') s WHERE s.key LIKE ? AND s.value=?",
                     (f"{PREFIX}{draft['ref']}-%", key)).fetchone():  # any line of this report: read anew, the lines can have other numbers
        return True  # the hospital sent this result too and has corrected it since
    same = lambda row: _plain(row["value_num"], row["value_text"]) == _plain(number, text)
    rows = vault.execute("SELECT name,value_num,value_text,unit,raw_json FROM observation WHERE substr(effective_at,1,10)=?", (draft["date"],))
    return any(fhir._normalized_name(r["name"]) == fhir._normalized_name(line["name"])
               and same(r)
               and fhir.same_unit(r["unit"]) == fhir.same_unit(unit)
               and any(f"{PREFIX}{draft['ref']}-" not in i for i in fhir._resource_ids(json.loads(r["raw_json"])) or {""}) for r in rows)


def _clear(vault, ref) -> int:
    rows = _rows_of(vault, ref)
    for row in rows:
        for identity in sorted(i for i in fhir._resource_ids(json.loads(row["raw_json"])) if f"{PREFIX}{ref}-" in i):
            current = vault.execute("SELECT * FROM observation WHERE id=?", (row["id"],)).fetchone()
            if current is not None:
                fhir._withdraw_row(vault, "observation", current, identity)
    return len(rows)


def drop_outdated(vault, draft) -> int:
    """Withdraw what this report alone stated before a correction, if another record states the corrected result: the line isn't
    saved a second time then, and without this the wrong value would stay beside the right one."""
    names = lambda key: {f"{PREFIX}{draft['ref']}-{line['line']}" for line in draft["lines"] if line.get(key)}
    gone = 0
    with write_txn(vault):
        for lines in (names("known"), names("skipped")):  # a line that the user left out goes along, as when others are saved
            for row in _rows_of(vault, draft["ref"]):
                ids = set(fhir._resource_ids(json.loads(row["raw_json"])))
                if ids and all(any(i == k or i.endswith("/" + k) for k in lines) for i in ids):
                    for identity in sorted(ids):
                        current = vault.execute("SELECT * FROM observation WHERE id=?", (row["id"],)).fetchone()
                        if current is not None:
                            fhir._withdraw_row(vault, "observation", current, identity)
                    gone += 1
            if not gone:
                break  # leaving out every line of a report is no way to take it out
    return gone


def save(vault, draft, numbers) -> int:
    """Save exactly these lines of the report, replacing what an earlier confirmation saved from it."""
    chosen = [line for line in draft["lines"] if line["line"] in set(numbers)]
    source, _ = sources.store_source(vault, folder(draft["ref"]) / draft["original"], SourceKind.OTHER)
    resources = [resource(draft, x) for x in chosen]
    with write_txn(vault):  # all or nothing: a full disk must not leave the earlier results deleted
        _clear(vault, draft["ref"])
        fhir.ingest(vault, {"resourceType": "Bundle", "type": "collection", "entry": [{"resource": r} for r in resources]}, source.id)
        on_file = {i for row in _rows_of(vault, draft["ref"]) for i in fhir._resource_ids(json.loads(row["raw_json"]))}
        if missing := {r["id"] for r in resources} - on_file:
            raise ReportError(f"{len(missing)} of the lines could not be saved, so nothing was changed")
    draft["saved"] = sorted(line["line"] for line in chosen)
    for line in chosen:
        line.update(approved=True, recheck=False)
    store(draft)
    return len(_rows_of(vault, draft["ref"]))


def remove(vault, draft) -> int:
    """Undo: the results, the kept original and the check page go. Results that another record states too stay."""
    from ..core.db import db_dir

    source = vault.execute("SELECT * FROM source_artifact WHERE sha256=?", (draft["sha256"],)).fetchone()
    # A report and an import can't share a file today, because both look at the content. If they ever do, the import keeps it.
    shared = source is not None and (source["kind"] != SourceKind.OTHER.value
                                     or vault.execute("SELECT 1 FROM import_run WHERE source_id=?", (source["id"],)).fetchone() is not None)
    kept = db_dir(vault) / "sources" / draft["sha256"]
    if kept.exists() and not shared:
        shutil.rmtree(kept)  # first, and with an error if it fails: until all is gone, undo can be repeated
    with write_txn(vault):
        gone = _clear(vault, draft["ref"])
        if source is not None and not shared:
            vault.execute("UPDATE observation SET source_id=NULL WHERE source_id=?", (source["id"],))
            vault.execute("DELETE FROM source_artifact WHERE id=?", (source["id"],))
    place = folder(draft["ref"])
    for path in sorted(place.iterdir(), key=lambda p: p.name == "draft.json"):  # last, so that a failed removal can be repeated
        shutil.rmtree(path) if path.is_dir() and not path.is_symlink() else path.unlink()
    place.rmdir()
    return gone


def _size(picture: Path):
    with picture.open("rb") as stream:
        head = stream.read(24)
    return struct.unpack(">II", head[16:24])


def page_html(draft, place) -> str:
    """Each page in full, and below it every line as a picture with what was read: a line alone doesn't show the column titles."""
    e, width, rows, sizes = html.escape, 860, [], {}
    visible = [line for line in draft["lines"] if not line.get("hidden")]
    pages = sorted({n for n, _ in draft["pages"]} | {line["page"] for line in visible})  # also a page on which nothing was read
    for line in [entry for n in pages for entry in (n, *(line for line in visible if line["page"] == n))]:
        if isinstance(line, int):
            whole = f"page-{line}.png"
            rows.append(f"<h2>Page {line}</h2>" + (
                "<p>This page can show something you have hidden, so it isn't shown in full. Compare with your own copy.</p>" if line in draft["private_pages"]
                else f"<img class='whole' src='{whole}' alt='Page {line} of the report'>" if (place / whole).is_file()
                else "<p>There is no picture of this page. Compare with your own copy.</p>")
                + ("" if any(x["page"] == line for x in draft["lines"]) else "<p>No result was read on this page.</p>"))
            continue
        name, strip = f"page-{line['page']}.png", "<em>no picture</em>"
        if "top" in line and (place / name).is_file():
            wide, tall = sizes.setdefault(name, _size(place / name))
            full = width * tall / wide
            strip = (f"<div class='strip' style='height:{(line['bottom'] - line['top']) * full:.0f}px'>"
                     f"<img src='{name}' alt='' style='margin-top:-{line['top'] * full:.0f}px'></div>")
        what = " ".join(filter(None, (line["value"], line.get("unit"), f"({line['flag'].lower()})" if line.get("flag") else "")))
        other = line.get("other")
        if line.get("printed") and line["printed"][0] != line["value"]:
            what += f" (printed as {line['printed'][0]})"
        note = "; ".join(line["why"]) + (f". The other reader has: {' '.join(filter(None, (other.get('name'), other['value'], other['unit'], other['range'])))}" if other else "")
        state = "saved" if line["line"] in draft["saved"] else "already in your records" if line.get("known") else "left out" if line.get("skipped") else "please check" if line["status"] == "check" else "read"
        rows.append(f"<section class='{line['status']}'><p class='page'>Line {line['line']}, page {line['page']}: {state}</p>{strip}"
                    f"<p><b>{e(line['name'])}</b>{' (' + e(line['specimen'].lower()) + ')' if line.get('specimen') else ''}: {e(what)}{', range ' + e(line['range']) if line.get('range') else ''}</p>"
                    f"{f'<p class=note>{e(note)}</p>' if note else ''}</section>")
    left_out = [f"{draft[k]} {what}" for k, what in (("pages_left_out", "pages"), ("lines_left_out", "lines")) if draft.get(k)]
    unread = "".join(f"<li>Page {u['page']}: {e(u['text'])}</li>" for u in draft["unread"] if not u.get("hidden"))
    return ("<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            "<title>Check your lab report</title><style>body{font:16px/1.45 system-ui;margin:2rem auto;max-width:900px;padding:0 1rem;"
            "color:#1c1c1e;background:#fff}section{border:1px solid #ccc;border-radius:8px;padding:.6rem 1rem;margin:.8rem 0}"
            ".check{border-color:#c77700;background:#fff8ec}.strip{overflow-x:auto;overflow-y:hidden;max-width:100%;border:1px solid #ddd}"
            ".whole{width:100%;border:1px solid #ddd}"
            f".strip img{{width:{width}px;display:block}}.page,.note{{color:#555;font-size:.88rem;margin:.3rem 0}}p{{margin:.4rem 0}}</style>"
            f"<h1>Check your lab report</h1><p>{'Your report' if draft.get('file_hidden') else e(draft['file'])}, taken on {e(draft['date'] or 'an unknown day')}. Look at the whole page first: "
            "is each value the newest one, and does it belong to the test beside it? Then compare each line with its picture. \"Read\" doesn't mean right. Tell your agent which lines are wrong. Nothing is saved before you say yes.</p>"
            + "".join(rows) + (f"<h2>Not read</h2><ul>{unread}</ul>" if unread else "") 
            + (f"<p>Too long to read in full: {' and '.join(left_out)} are missing here.</p>" if left_out else "") + "</html>")
