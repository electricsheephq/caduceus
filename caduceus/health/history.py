"""Allergies, intolerances and past operations: one table for imported records and the user's own entries.

A statement that no allergy is known is kept in the record's words and marked ``none_known``; it is never an allergy.
Older exports write the same resources with string statuses, ``substance`` and ``notPerformed``; those are read too.
"""
from __future__ import annotations

import json
import re

from ..core import search, sources
from ..core.policy import (Category, SENSITIVE, _readings, categorize, hidden_sensitive, medication_category, medication_topics,
                           sensitive_categories, visible)
from . import fhir

KINDS = {"AllergyIntolerance": "allergy", "Procedure": "procedure"}
_WITHDRAWN = {"allergy": {"entered-in-error", "refuted"}, "procedure": {"entered-in-error", "not-done", "cancelled"}}
_NOT_CURRENT = ("inactive", "resolved")
# Codes that state an absence, with wording for a record that gives no text (SNOMED CT and the FHIR IPS absent codes).
_NONE_CODES = {
    "716186003": "No known allergies", "160244002": "No known allergies", "409137002": "No known drug allergies",
    "429625007": "No known food allergies", "428607008": "No known environmental allergies",
    "no-known-allergies": "No known allergies", "no-known-medication-allergies": "No known medication allergies",
    "no-known-food-allergies": "No known food allergies",
    "no-known-environmental-allergies": "No known environmental allergies",
    "no-allergy-info": "No information about allergies", "no-known-procedures": "No known procedures",
    "no-procedure-info": "No information about past procedures", "1631000175102": "Not asked",
}


# The sentences that state an absence, word by word after _words(). Anything else is an entry: a missed statement only
# shows its own words in the table, but a wrong match would hide an allergy.
_KIND = r"(?:food|drugs?|medications?|medicines?|environmental|latex)"
_KINDS = rf"{_KIND}(?:(?: or| and)? {_KIND})*"
_THING = r"(?:allerg(?:y|ies)|intolerances?|reactions?|surger(?:y|ies)|operations?|procedures?|surgical history)"
_NO = (rf"(?:(?:i|patient|pt) (?:have|has) )?no (?:(?:known|past|prior|previous|current|active|reported|recorded) )*(?:{_KINDS} )?(?:adverse )?{_THING}"
       rf"(?: or (?:{_KINDS} )?{_THING})*(?: to (?:any )?{_KINDS})?"
       r"(?: (?:known|noted|reported|recorded|documented|listed|identified|information|available|on file|at this time|situation))*")
_NOTHING = re.compile(
    rf"(?:(?:allerg(?:y|ies)|(?:past )?surgical history|surgeries|operations|procedures) (?:status )?(?:is |are )?)?"
    rf"(?:nka|nkda|nkfa|nkma|na|nil|none(?: known| reported| recorded| on file| at this time)?|unknown|{_NO}"
    r"|(?:patient )?(?:not (?:asked|on file|recorded|known)|denies (?:any )?(?:known )?(?:allergies|surgeries)))"
    rf"(?: (?:nka|nkda|{_NO}))*"
    r"|unknown allergies|i a?m not allergic to anything|i do not have any allergies"
    r"|(?:i )?(?:have )?never had (?:an operation|any operations|surgery|any surgery)")


def _words(text):
    return re.findall(r"\w+", text.lower().replace("’", "'").replace("n't", " not").replace("n/a", "na"))


def _states_nothing(text):
    return bool(_NOTHING.fullmatch(" ".join(_words(text))))


# Operations whose name alone says something about a sensitive topic, as policy.medication_category does for drugs.
_SENSITIVE_PROCEDURES = (
    (re.compile(r"hysterectom|oophorectom|salping|vasectom|tubal (?:ligation|occlusion)|sterili[sz]ation|ca?esar[ei]an"
                r"|\bc[- ]?section|labou?r (?:and|&) delivery|amniocentes|fo?etal monitor|dilation and curettage|\bd ?& ?c\b|hysteroscop|orchi(?:d?ec|dec)tom|intrauterine|\biud\b"
                r"|embryo|(?:egg|oocyte) retrieval|(?:vaginal|forceps|breech) (?:birth|delivery)", re.I), Category.REPRODUCTIVE),
    (re.compile(r"electroconvulsive|\bect\b|transcranial magnetic|psychotherap", re.I), Category.MENTAL_HEALTH),
    (re.compile(r"(?:prophylactic|risk[- ]reducing) (?:bilateral |double )?(?:mastectom|surger)", re.I),
     Category.CANCER_RISK),
)
_SENSITIVE_PROCEDURE_CODES = (  # CPT gynecology, maternity care and psychiatry; ICD-10-PCS obstetrics and mental health
    ("http://www.ama-assn.org/go/cpt", re.compile(r"5[89]\d{3}|55250"), Category.REPRODUCTIVE),
    ("http://www.ama-assn.org/go/cpt", re.compile(r"90(?:7[89]|8\d)\d"), Category.MENTAL_HEALTH),
    ("http://www.cms.gov/Medicare/Coding/ICD10", re.compile(r"1[0-9A-Z]{6}"), Category.REPRODUCTIVE),
    ("http://www.cms.gov/Medicare/Coding/ICD10", re.compile(r"G[0-9A-Z]{6}"), Category.MENTAL_HEALTH),
)


def _concept(value):
    """(code system, code, name) of one concept, or None when it has neither words nor a code."""
    concept = fhir._report_concept(value)
    system, code, name = fhir._concept(concept)
    return (system, code, " ".join(name.split())) if (fhir._display(concept) or code) and name.strip() else None


def _names(value):
    return ", ".join(dict.fromkeys(found[2] for item in fhir._read_objects(value) if (found := _concept(item))))


def _codes(value):
    """Status codes, whether written as a concept (R4) or as a plain string (older exports)."""
    if isinstance(value, str):
        return [value.strip().lower()]
    concept = fhir._report_concept(value)
    return [str(code).strip().lower() for code in (*(c.get("code") for c in concept["coding"]), concept.get("text")) if code]


def _day(value):
    """A date as precise as it was given; a timestamp keeps its own calendar day."""
    return fhir._date_value(value.strip()[:10])[0] if isinstance(value, str) else None


def _when(resource, prefix):
    period = fhir._report_object(resource.get(f"{prefix}Period"))
    start = _day(resource.get(f"{prefix}DateTime") or period.get("start") or resource.get(prefix))
    age = fhir._read_quantity(resource.get(f"{prefix}Age"))
    unit = age.get("unit") or {"a": "years", "mo": "months"}.get(age.get("code"), age.get("code") or "")
    words = f"at age {age['value']} {unit}".strip() if "value" in age else fhir._report_text(resource.get(f"{prefix}String"))
    return start, {"until": _day(period.get("end")), "when": words}


def _reactions(value):
    found = []
    for reaction in fhir._read_objects(value):
        text = _names(reaction.get("manifestation")) or fhir._report_text(reaction.get("description"))
        severity = reaction.get("severity")
        if text or isinstance(severity, str):
            found.append((text or "reaction") + (f" ({severity})" if isinstance(severity, str) else ""))
    return "; ".join(dict.fromkeys(found))


def _parse(kind, resource):
    """The displayed fields of one resource; None when nothing names the substance or the operation."""
    note = "\n".join(text for n in fhir._read_objects(resource.get("note")) if (text := fhir._report_text(n.get("text"))))
    if kind == "allergy":
        named = _concept(resource.get("code")) or _concept(resource.get("substance")) or next(
            (c for r in fhir._read_objects(resource.get("reaction")) if (c := _concept(r.get("substance")))), None)
        occurred, details = _when(resource, "onset")
        allergens = resource.get("category")
        clinical, verification = _codes(resource.get("clinicalStatus")), _codes(resource.get("verificationStatus"))
        if not clinical and not verification:
            for code in _codes(resource.get("status")):
                (clinical if code in ("active", *_NOT_CURRENT) else verification).append(code)
        kind_word, criticality = resource.get("type"), fhir._report_label(resource.get("criticality"))
        details.update(
            type=kind_word if kind_word in ("allergy", "intolerance") else None,
            allergens=[a for a in (allergens if isinstance(allergens, list) else [allergens]) if isinstance(a, str)],
            reaction=_reactions(resource.get("reaction")),
            criticality={"CRITH": "high", "CRITL": "low", "CRITU": "unable-to-assess"}.get(criticality, criticality),
            clinical=next(iter(clinical), None), verification=next(iter(verification), None))
    else:
        named = _concept(resource.get("code"))
        occurred, details = _when(resource, "performed")
        details.update(body_site=_names(resource.get("bodySite")), status=next(iter(_codes(resource.get("status"))), None))
    if named is None:
        return None
    system, code, name = named
    codes = {c.get("code") for c in fhir._report_concept(resource.get("code"))["coding"]}
    stated = next((c for c in (code, *sorted(filter(None, codes))) if c in _NONE_CODES), None)
    if stated is not None and name == code:
        name = _NONE_CODES[stated]
    # A code states nothing for wording in any language, but never over English text that goes on to name something.
    goes_on = re.match(rf"(?:{_NOTHING.pattern})(?!\S)", " ".join(_words(name)))
    nothing = _states_nothing(name) or stated is not None and not goes_on
    details.update(note=note, none_known=nothing and not details.get("reaction"))  # someone reacted to something
    return {"kind": kind, "code_system": system, "code": code, "name": name, "occurred": occurred,
            "recorded": _day(resource.get("recordedDate")), "details": {k: v for k, v in details.items() if v}}


def _concepts(resource):
    return [fhir._report_concept(item) for part in (resource, *fhir._read_objects(resource.get("reaction")))
            for field in ("code", "substance", "reasonCode", "bodySite", "complication", "manifestation")
            for item in fhir._read_objects(part.get(field))]


def _procedure_topics(text, concepts):
    """The topics an operation's name or codes point to, in the order of the tables above."""
    codings = [(c.get("system"), str(c.get("code") or "").upper()) for concept in concepts for c in concept["coding"]]
    return [cat for pattern, cat in _SENSITIVE_PROCEDURES if pattern.search(text)] + [
        cat for system, pattern, cat in _SENSITIVE_PROCEDURE_CODES for own, code in codings
        if own == system and pattern.fullmatch(code)]


def _topics(entry, resource, *, among=SENSITIVE):
    """Every sensitive topic in the entry or its record, including fields never displayed. One category is stored, but
    an entry can touch several topics (an operation or a drug named in a note, too), and hiding any of them hides it."""
    texts, concepts = [title(entry), body(entry), *search._strings(resource)], _concepts(resource)
    found = {fhir._code_category(c.get("system"), str(c.get("code") or "").strip().upper())
             for concept in concepts for c in concept["coding"]}
    found.update((resource.get("_caduceus") or {}).get("topics", ()))  # from merged or replaced copies of the record
    found.update(_procedure_topics("", concepts))
    for words in texts:
        found |= sensitive_categories(words, among=among)
        for reading in _readings(words):  # line breaks and look-alike characters don't hide a name
            found.update(medication_topics(reading), _procedure_topics(reading, ()))
    return among & {Category(topic) for topic in found if topic is not None}


def merge_stored(vault, other):
    """Keep what a replay leaves out because the entry is already stored: the record's topics and, when both say the
    same, its id. Without the id, taking back one record would delete an entry the other still states."""
    entry, document = entry_of(other), json.loads(other["raw_json"])
    topics, ids, key = _topics(entry, document), fhir._resource_ids(document), other["dedupe_key"]
    rows = vault.execute("SELECT * FROM health_history WHERE source='fhir' AND kind=?" + ("" if topics else " AND dedupe_key=?"),
                         (other["kind"], *(() if topics else (key,)))).fetchall()
    for row in rows:
        kept = json.loads(row["raw_json"])
        own, mine = kept["_caduceus"], fhir._resource_ids(kept)
        if row["dedupe_key"] == key:
            own["resource_ids"] = sorted(mine | ids)
        elif not (mine & ids and _same(row, entry)):
            continue
        if topics:
            own["topics"] = sorted(topics | set(own.get("topics", ())))
        vault.execute("UPDATE health_history SET raw_json=? WHERE id=?",
                      (json.dumps(kept, sort_keys=True, separators=(",", ":")), row["id"]))


def _category(entry, concepts=()):
    """Sensitive when any code or word of the entry is; every topic is checked again on each read."""
    category = fhir._category(list(concepts), Category.RECORDS)
    text = f"{title(entry)}\n{body(entry)}"
    if category not in SENSITIVE:
        category = categorize(text=text, default=Category.RECORDS)
    if category not in SENSITIVE and entry["kind"] == "allergy":  # an allergy to a drug says it was once taken
        category = medication_category(text)
    if category not in SENSITIVE and entry["kind"] == "procedure":
        category = next(iter(_procedure_topics(text, concepts)), None)
    return category if category in SENSITIVE else Category.RECORDS


def entry_of(row):
    return {**{k: row[k] for k in ("kind", "code_system", "code", "name", "occurred", "recorded")},
            "details": json.loads(row["details_json"])}


def count_name(kind, details):
    """Statements that nothing is known are counted apart: they are not allergies or operations."""
    return {"allergy": "no_known_allergies", "procedure": "no_known_procedures"}[kind] if details.get("none_known") else kind


def when_text(entry):
    """The onset or operation date in words that keep its precision; empty when none was given."""
    details, start = entry["details"], entry["occurred"]
    until = details.get("until")
    text = (f"{start} to {until}" if start and until and until != start else start
            or (f"until {until}" if until else details.get("when", "")))
    return f"about {text}" if text and details.get("approximate") else text


def status_text(entry):
    details = entry["details"]
    if entry["kind"] == "allergy":
        return ", ".join(details[k] for k in ("clinical", "verification") if details.get(k))
    status = details.get("status")
    return status if status in (None, "completed") else f"{status}: not recorded as done"


def title(entry):
    details, marks = entry["details"], ""
    if entry["kind"] == "allergy":
        if details.get("verification") not in (None, "confirmed"):
            marks += f" [verification: {details['verification']}]"
        if details.get("clinical") in _NOT_CURRENT:
            marks += f" [not current: {details['clinical']}]"
    elif details.get("status") not in (None, "completed"):
        marks = f" [{status_text(entry)}]"
    return entry["name"] + marks


def body(entry):
    details = entry["details"]
    if details.get("none_known"):
        lines = [f"{entry['name']}. A statement kept as recorded; it is not an entry for an allergy or an operation."]
    elif entry["kind"] == "allergy":
        what = (details.get("type") or "allergy or intolerance").capitalize()
        lines = [f"{what}: {entry['name']}", ("Category", ", ".join(details.get("allergens", ()))),
                 ("Reaction", details.get("reaction")), ("Criticality", details.get("criticality"))]
    else:
        lines = [f"Operation or procedure: {entry['name']}", ("Body site", details.get("body_site"))]
    lines += [("Status", status_text(entry)), ("Onset" if entry["kind"] == "allergy" else "Date", when_text(entry)),
              ("Recorded", entry["recorded"]), ("Note", details.get("note"))]
    return "\n".join(line if isinstance(line, str) else f"{line[0]}: {line[1]}" for line in lines
                     if isinstance(line, str) or line[1])


def shown(policy, row):
    """The entry's category, its base category (records) and every topic it touches."""
    if not visible(policy, row["category"], kind=row["kind"]):
        return False
    hidden = hidden_sensitive(policy)
    return not hidden or not _topics(entry_of(row), json.loads(row["raw_json"] or "{}"), among=hidden)


def _index(vault, ref, entry, category):
    search.index_doc(vault, kind=entry["kind"], ref=str(ref), title=title(entry), body=body(entry), category=category,
                     ts=entry["occurred"] or entry["details"].get("until") or entry["recorded"])


def remove(vault, row):
    search.remove_doc(vault, kind=row["kind"], ref=str(row["id"]))
    vault.execute("DELETE FROM health_history WHERE id=?", (row["id"],))


def _insert(vault, entry, category, *, source, key, source_id=None, raw=None, ref=None):
    ref = vault.execute(
        "INSERT INTO health_history(id,kind,code_system,code,name,occurred,recorded,details_json,category,source,"
        "source_id,dedupe_key,raw_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ref, entry["kind"], entry["code_system"], entry["code"], entry["name"], entry["occurred"], entry["recorded"],
         json.dumps(entry["details"], sort_keys=True), category.value, source, source_id, key, raw,
         sources.now_iso())).lastrowid
    _index(vault, ref, entry, category)
    return ref


def _same(row, entry):
    """Same name, or same code in the same named code system: clinics reuse local codes, and a missed match keeps both."""
    return (None not in (entry["code"], entry["code_system"])
            and (row["code_system"], row["code"]) == (entry["code_system"], entry["code"])
            or fhir._normalized_name(row["name"]) == fhir._normalized_name(entry["name"]))


def _withdraw(vault, kind, identity, entry, *, unique, keep=None, shared=None):
    """Take one resource's assertion off the stored rows; a row nothing else asserts is deleted and returned.

    A bare id can repeat across providers, so it must also match by code or name when the resource gives one.
    Rows that stay for another resource are added to *shared*."""
    removed = []
    if identity is None:
        return removed
    for row in vault.execute(
            "SELECT * FROM health_history WHERE source='fhir' AND kind=? AND EXISTS (SELECT 1 FROM "
            "json_each(raw_json,'$._caduceus.resource_ids') WHERE value=?)", (kind, identity)).fetchall():
        if row["dedupe_key"] == keep or not (unique or entry is None or _same(row, entry)):
            continue
        document = json.loads(row["raw_json"])
        others = fhir._resource_ids(document) - {identity}
        if others:
            if shared is not None:
                shared.append(row)
            document["_caduceus"]["resource_ids"] = sorted(others)
            vault.execute("UPDATE health_history SET raw_json=? WHERE id=?",
                          (json.dumps(document, sort_keys=True, separators=(",", ":")), row["id"]))
        else:
            remove(vault, row)
            removed.append(row)
    return removed


def import_resource(vault, resource, source_id, counts, full_url=None):
    """Store, replace or withdraw one AllergyIntolerance or Procedure. The caller owns the transaction."""
    def count(name):
        counts[name] = counts.get(name, 0) + 1

    resource = {name: value for name, value in resource.items() if name != "_caduceus"}  # our own notes, never a file's
    kind = KINDS[resource["resourceType"]]
    identity, entry = fhir._report_identity(resource, full_url), _parse(kind, resource)
    unique = identity is not None and identity != resource.get("id")
    states = {code for field in ("status", "clinicalStatus", "verificationStatus") for code in _codes(resource.get(field))}
    if states & _WITHDRAWN[kind] or True in (resource.get("notPerformed"), resource.get("notDone")):
        fhir._skip(counts, resource["resourceType"], "status")
        for _ in _withdraw(vault, kind, identity, entry, unique=unique):
            count(f"{kind}_retracted")
        return
    if entry is None:
        fhir._skip(counts, resource["resourceType"], "unnamed")
        return
    # Everything displayed is in the key, so two providers' different reactions to one substance both stay.
    key = fhir._key([entry[k] for k in ("kind", "code_system", "code", "occurred", "recorded", "details")]
                    + [fhir._normalized_name(entry["name"])])
    category = _category(entry, _concepts(resource))
    shared = []
    replaced = _withdraw(vault, kind, identity, entry, unique=unique, keep=key, shared=shared)
    if category not in SENSITIVE:  # an earlier copy filed as sensitive stays so
        category = Category(next((r["category"] for r in replaced if r["category"] in SENSITIVE), category))
    topics = {topic for old in (*replaced, *shared) for topic in _topics(entry_of(old), json.loads(old["raw_json"]))}
    row = vault.execute("SELECT * FROM health_history WHERE dedupe_key=?", (key,)).fetchone()
    if row is not None:
        document = json.loads(row["raw_json"])
        # The row keeps the first record's text, so what the others touch is kept beside it.
        if topics := topics | _topics(entry, resource) | _topics(entry_of(row), document):
            document["_caduceus"]["topics"] = sorted(topics)
        ids = fhir._resource_ids(document) | ({identity} if identity else set())
        document["_caduceus"]["resource_ids"] = sorted(ids)
        if row["category"] in SENSITIVE:
            category = Category(row["category"])
        vault.execute("UPDATE health_history SET raw_json=?,category=? WHERE id=?",
                      (json.dumps(document, sort_keys=True, separators=(",", ":")), category.value, row["id"]))
        _index(vault, row["id"], entry_of(row), category)
        return
    raw = fhir._raw(resource, fhir._date_value(entry["occurred"])[1], resource_ids=[identity] if identity else [],
                    **({"full_url": full_url} if full_url else {}), **({"topics": sorted(topics)} if topics else {}))
    _insert(vault, entry, category, source="fhir", key=key, source_id=source_id, raw=raw,
            ref=replaced[0]["id"] if replaced else None)  # a changed record keeps its ref
    count(f"{kind}_updated" if replaced else count_name(kind, entry["details"]))


def user_row(vault, kind, name, occurred, details):
    """The user's entry for the same allergy, or the same operation at the same date and site."""
    return vault.execute("SELECT * FROM health_history WHERE dedupe_key=?",
                         (_user_key(kind, name, occurred, details),)).fetchone()


def earlier(row):
    """What the user's entry said before each correction, oldest first."""
    return json.loads(row["raw_json"] or "{}").get("_caduceus", {}).get("earlier", []) if row["source"] == "user" else []


def save_user(vault, entry, row=None):
    """Store what the user confirmed: a new entry, or the new content of *row*. Returns ``(row, outcome)``."""
    nothing = _states_nothing(entry["name"]) and not entry["details"].get("reaction")
    details = {**entry["details"], **({"none_known": True} if nothing else {})}
    entry = {**entry, "code_system": None, "code": None, "details": details, "recorded": sources.now_iso()[:10]}
    category, key = _category(entry), _user_key(entry["kind"], entry["name"], entry["occurred"], details)
    if row is None:
        ref, outcome = _insert(vault, entry, category, source="user", key=key), "recorded"
    else:
        ref, old, outcome = row["id"], entry_of(row), "updated"
        if all(old[k] == entry[k] for k in ("name", "occurred", "details")):
            return row, "already_recorded"
        if category not in SENSITIVE and row["category"] in SENSITIVE:
            category = Category(row["category"])
        if vault.execute("SELECT 1 FROM health_history WHERE dedupe_key=? AND id<>?", (key, ref)).fetchone():
            raise ValueError("another entry already has this name and date")
        # The entry keeps what the change doesn't mention, so it keeps its topics too.
        topics = sorted(_topics(old, json.loads(row["raw_json"] or "{}")))
        # The version it replaces stays inside the entry, so a wrong correction loses nothing, and it goes with the entry.
        kept = {"earlier": [*earlier(row), {k: old[k] for k in ("name", "occurred", "recorded", "details")}],
                **({"topics": topics} if topics else {})}
        vault.execute("UPDATE health_history SET name=?,occurred=?,recorded=?,details_json=?,category=?,dedupe_key=?,"
                      "raw_json=? WHERE id=?", (entry["name"], entry["occurred"], entry["recorded"],
                                                json.dumps(details, sort_keys=True), category.value, key,
                                                json.dumps({"_caduceus": kept}, sort_keys=True), ref))
        _index(vault, ref, entry, category)
    return vault.execute("SELECT * FROM health_history WHERE id=?", (ref,)).fetchone(), outcome


def _user_key(kind, name, occurred, details):
    parts = ["user", kind, fhir._normalized_name(name)]
    return fhir._key(parts if kind == "allergy" else [*parts, occurred, fhir._normalized_name(details.get("body_site", ""))])
