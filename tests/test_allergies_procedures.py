"""Allergies, intolerances and past operations (#29): import, chat, search, brief, privacy, upgrade. Invented data."""
import json
import shutil
import sqlite3
import zipfile
from datetime import date

import pytest

from caduceus import ops, tools
from caduceus.brief import write_brief
from caduceus.core import db, search, sources
from caduceus.core.policy import Policy
from caduceus.health import apple, fhir, history, replay
from caduceus.tools import ToolError
from typed_commands import with_code

TODAY = date(2026, 12, 1)
STANDARD = Policy(level="standard")


def _coded(text, code=None, system="http://snomed.info/sct"):
    return {"text": text, **({"coding": [{"system": system, "code": code, "display": text}]} if code else {})}


def _state(code):
    return {"coding": [{"code": code}]}


def _allergy(rid="a1", name="Penicillin", **extra):
    return {"resourceType": "AllergyIntolerance", "id": rid, "code": _coded(name), "clinicalStatus": _state("active"),
            "verificationStatus": _state("confirmed"), **extra}


def _procedure(rid="p1", name="Hernia repair", status="completed", **extra):
    return {"resourceType": "Procedure", "id": rid, "code": _coded(name), "status": status, **extra}


def _bundle(*resources):
    return {"resourceType": "Bundle", "entry": [{"resource": r} for r in resources]}


@pytest.fixture
def load(vault, tmp_path):
    def run(*resources):
        path = tmp_path / f"records-{vault.execute('SELECT count(*) FROM source_artifact').fetchone()[0]}.json"
        path.write_text(json.dumps(_bundle(*resources)))
        result = fhir.import_fhir(vault, sources.store_source(vault, path, "fhir")[0])
        assert result.status == "succeeded", result.errors
        return result
    return run


@pytest.fixture
def capture(fake_ctx):
    return lambda **args: ops.capture_tool(fake_ctx, args)


@pytest.fixture
def find(fake_ctx):
    return lambda **args: ops.search_tool(fake_ctx, args)


def _entries(vault, kind="allergy"):
    return [history.entry_of(r) for r in vault.execute("SELECT * FROM health_history WHERE kind=? ORDER BY id", (kind,))]


def _page(vault, tmp_path, policy=Policy()):
    return write_brief(vault, None, tmp_path / "out", policy=policy, today=TODAY).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_samples(monkeypatch):
    monkeypatch.setattr("caduceus.brief._trend_section", lambda *a: ("", 0))


# ---------------------------------------------------------------- import

def test_allergy_fields_are_searchable_with_source_and_date(load, vault, find):
    result = load(_allergy(type="allergy", category=["medication"], criticality="high", onsetDateTime="2012-05",
                           recordedDate="2020-03-04T09:00:00Z", note=[{"text": "Seen in clinic"}],
                           reaction=[{"manifestation": [_coded("Hives"), _coded("Wheezing")], "severity": "severe"}]))
    assert result.counts["allergy"] == 1 and result.counts["ignored"] == 0
    hit, = find(query="penicillin allergies", kinds=["allergy"])["results"]
    assert (hit["title"], hit["date"], hit["source"], hit["source_id"]) == ("Penicillin", "2012-05", "fhir", result.source_id)
    record = find(ref=hit["ref"])
    assert record["source"] == "fhir"
    assert record["body"].splitlines() == [
        "Allergy: Penicillin", "Category: medication", "Reaction: Hives, Wheezing (severe)", "Criticality: high",
        "Status: active, confirmed", "Onset: 2012-05", "Recorded: 2020-03-04", "Note: Seen in clinic"]
    assert find(kinds=["allergy"])["results"][0]["ref"] == hit["ref"]


@pytest.mark.parametrize("when,shown,ts", [
    ({"performedDateTime": "2019"}, "2019", "2019"),
    ({"performedDateTime": "2019-05"}, "2019-05", "2019-05"),
    ({"performedDateTime": "2019-05-03T23:30:00-05:00"}, "2019-05-03", "2019-05-03"),
    ({"performedPeriod": {"start": "2019-05-03", "end": "2019-05-06"}}, "2019-05-03 to 2019-05-06", "2019-05-03"),
    ({"performedPeriod": {"end": "2019-06"}}, "until 2019-06", "2019-06"),
    ({"performedString": "in early childhood"}, "in early childhood", None),
    ({"performedAge": {"value": 7, "code": "a"}}, "at age 7 years", None),
    ({"performedDateTime": "2019-13-40"}, "", None),
    ({}, "", None),
])
def test_procedure_dates_keep_their_precision_and_undated_ones_are_kept(load, vault, find, when, shown, ts):
    load(_procedure(bodySite=[_coded("Left groin")], note=[{"text": "Mesh placed"}], **when))
    entry, = _entries(vault, "procedure")
    assert history.when_text(entry) == shown
    hit, = find(query="hernia", kinds=["procedure"])["results"]
    assert hit["date"] == ts
    text = find(ref=hit["ref"])["body"]
    assert "Body site: Left groin" in text and "Note: Mesh placed" in text


def test_apple_health_clinical_records(vault, samples, tmp_path):
    path = tmp_path / "export.zip"
    old_style = {"resourceType": "AllergyIntolerance", "id": "d1", "substance": _coded("Peanut"), "status": "active",
                 "category": "food", "criticality": "CRITH", "recordedDate": "2015-02-03", "note": {"text": "Avoids it"},
                 "onset": "2004"}
    not_performed = {"resourceType": "Procedure", "id": "d2", "code": _coded("Tonsillectomy"), "status": "completed",
                     "notPerformed": True}
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("apple_health_export/export.xml", "<HealthData></HealthData>")
        for n, resource in enumerate((old_style, not_performed, _procedure(performedDateTime="2019"))):
            archive.writestr(f"apple_health_export/clinical-records/{n}.json", json.dumps(resource))
    result = apple.import_apple_health(samples, vault, sources.store_source(vault, path, "apple_health")[0])
    assert result.status == "succeeded" and result.counts["allergy"] == result.counts["procedure"] == 1
    peanut, = _entries(vault)
    assert peanut["name"] == "Peanut" and peanut["occurred"] == "2004" and peanut["recorded"] == "2015-02-03"
    assert peanut["details"] == {"allergens": ["food"], "clinical": "active", "criticality": "high", "note": "Avoids it"}
    assert [e["name"] for e in _entries(vault, "procedure")] == ["Hernia repair"]


@pytest.mark.parametrize("resource", [
    _allergy(verificationStatus=_state("entered-in-error")), _allergy(verificationStatus=_state("refuted")),
    _allergy(verificationStatus="entered-in-error"), _procedure(status="entered-in-error"),
    _procedure(status="not-done"), _procedure(notDone=True)])
def test_withdrawn_and_not_done_never_stored_and_retract_an_earlier_copy(load, vault, find, resource):
    kind = history.KINDS[resource["resourceType"]]
    first = _allergy() if kind == "allergy" else _procedure(status="in-progress")
    assert load(resource).counts == {**load(_bundle()).counts, f"skipped:{resource['resourceType']}:status": 1}
    load(first)
    assert find(kinds=[kind])["results"]
    minimal = {k: v for k, v in resource.items() if k != "code"}
    minimal["note"] = [{"text": "sent again"}]
    assert load(minimal).counts[f"{kind}_retracted"] == 1
    assert find(kinds=[kind])["results"] == [] and _entries(vault, kind) == []


def test_retraction_keeps_another_providers_copy_and_a_reused_id(load, vault):
    load(_allergy("a1"), _allergy("b1"), _allergy("a1", "Latex"))
    assert [e["name"] for e in _entries(vault)] == ["Penicillin", "Latex"]
    load(_allergy("a1", verificationStatus=_state("entered-in-error")))  # names Penicillin, so Latex stays
    assert [e["name"] for e in _entries(vault)] == ["Penicillin", "Latex"]
    load(_allergy("b1", verificationStatus=_state("entered-in-error")))
    assert [e["name"] for e in _entries(vault)] == ["Latex"]


def test_unfinished_procedure_is_labelled(load, vault, find, tmp_path):
    load(_procedure(status="preparation"))
    assert find(kinds=["procedure"])["results"][0]["title"] == "Hernia repair [preparation: not recorded as done]"
    assert "preparation: not recorded as done" in _page(vault, tmp_path)


def test_duplicate_import_and_a_changed_record(load, vault, find):
    records = (_allergy(recordedDate="2020-01-02"), _procedure(performedDateTime="2019"))
    load(*records)
    ref = find(kinds=["allergy"])["results"][0]["ref"]
    again = load(*records, _allergy("zz", "Latex"))  # another file with the same records
    assert (again.counts["allergy"], "procedure" in again.counts) == (1, False)
    changed = load(_allergy(recordedDate="2020-01-02", clinicalStatus=_state("resolved")))
    assert changed.counts["allergy_updated"] == 1 and "allergy" not in changed.counts
    assert [e["name"] for e in _entries(vault)] == ["Penicillin", "Latex"]
    assert find(ref=ref)["title"] == "Penicillin [not current: resolved]"


def test_two_providers_different_reactions_both_stay(load, vault):
    load(_allergy("a", reaction=[{"manifestation": [_coded("Anaphylaxis")]}]), _allergy("b"))
    assert [e["details"].get("reaction") for e in _entries(vault)] == ["Anaphylaxis", None]


@pytest.mark.parametrize("code,name", [
    (_coded("No Known Allergies"), "No Known Allergies"), (_coded("NKDA"), "NKDA"),
    (_coded("Aucune allergie connue", "716186003"), "Aucune allergie connue"),
    ({"coding": [{"system": "http://snomed.info/sct", "code": "409137002"}]}, "No known drug allergies")])
def test_no_known_allergies_is_kept_as_a_statement(load, vault, tmp_path, capture, code, name):
    result = load({**_allergy(recordedDate="2023-04-05"), "code": code})
    assert result.counts["no_known_allergies"] == 1 and "allergy" not in result.counts
    assert _entries(vault)[0]["details"]["none_known"] is True
    assert capture(op="settings")["counts"]["allergies"] == 0
    page = _page(vault, tmp_path)
    assert f"Your health records say “{name}” (recorded 2023-04-05; active, confirmed)." in page
    assert "<th>Substance" not in page and "No allergies or intolerances are recorded" not in page


def test_no_known_procedures_is_not_an_operation(load, vault, tmp_path):
    assert load(_procedure(name="No past surgical history")).counts["no_known_procedures"] == 1
    page = _page(vault, tmp_path)
    assert "Your health records say “No past surgical history” (no date given)." in page and "<th>Operation" not in page


def test_an_exception_names_an_allergy(load, vault):
    load({**_allergy(), "code": _coded("No known drug allergies except penicillin")})
    assert "none_known" not in _entries(vault)[0]["details"]


def test_malformed_resources_never_fail_an_import(load, vault):
    odd = [{"resourceType": t, "id": 5, field: value} for t in history.KINDS for value in ("x", 7, [], [None, 3], {"a": 1}, True)
           for field in ("code", "status", "category", "reaction", "note", "bodySite", "clinicalStatus", "onsetPeriod",
                         "performedPeriod", "performedDateTime", "onsetAge", "criticality", "type", "reasonCode")]
    result = load(*odd, _allergy(category=7, reaction=[{"severity": 3, "manifestation": "x"}], note="x"), _procedure(bodySite=4))
    assert [e["name"] for e in _entries(vault) if e["name"] == "Penicillin"] == ["Penicillin"]
    assert any("no readable name" in warning for warning in result.warnings)


STATEMENTS = """No Known Allergies|NKA|NKDA|None|No known allergy (situation)|Allergies not on file|No allergy information available
No known food, drug, or latex allergies|NKDA - No Known Drug Allergies|Allergies: NKDA|No allergies noted|Not on File|Unknown
I'm not allergic to anything|I’m not allergic to anything|I don't have any allergies|No known allergies to medications|N/A
Patient not asked|Unknown allergies|Allergy status unknown|No past surgical history|No surgeries|Surgical history: none
Never had an operation|I have no allergies|Patient has no known allergies"""
ENTRIES = """No known drug allergies (except penicillin)|No known allergies to medications other than penicillin
no allergies to food, penicillin gives me hives|NKDA (codeine intolerance)|No scalpel vasectomy procedure
No surgery (hernia repair 2019)|No stitch cataract surgery|Unknown medication|No known drug allergies except penicillin
NKDA, latex allergy|NKDA, latex|Latex allergy, no known drug allergies|No known drug allergies, food intolerance
Allergy to unknown medication|No other known allergies|Nickel|Hernia repair"""


@pytest.mark.parametrize("text,nothing", [(t, n) for table, n in ((STATEMENTS, True), (ENTRIES, False))
                                          for t in table.replace("\n", "|").split("|")])
def test_which_texts_state_nothing(load, capture, find, text, nothing):
    counts = load({**_allergy(), "code": _coded(text)}).counts
    assert ("no_known_allergies" in counts, "allergy" in counts) == (nothing, not nothing)
    assert capture(op="allergy", name=text, confirm=True).get("none_known", False) is nothing
    assert {r["title"] for r in find(kinds=["allergy"])["results"]} == {text}  # the full words, either way


def test_a_reaction_to_something_unknown_is_never_nothing(load, capture, vault, tmp_path):
    reacted = {"reaction": [{"manifestation": [{"text": "Anaphylaxis"}], "severity": "severe"}]}
    load({**_allergy("a", **reacted), "code": _coded("Unknown")},
         {**_allergy("b", **reacted), "code": _coded("No known allergies", "716186003")})
    capture(op="allergy", name="unknown", reaction="hives", confirm=True)
    assert [e["details"].get("none_known", False) for e in _entries(vault)] == [False] * 3
    page = _page(vault, tmp_path)
    assert page.count("Anaphylaxis") == 2 and "hives" in page


def test_not_asked_code_is_a_statement(load, vault):
    code = {"text": "Not on File", "coding": [{"system": "http://snomed.info/sct", "code": "1631000175102",
                                               "display": "Patient not asked"}]}
    load({**_allergy("a"), "code": code}, {**_allergy("b"), "code": {"coding": [{"code": "1631000175102"}]}},
         {**_allergy("c"), "code": _coded("No known drug allergies (except penicillin)", "409137002")},
         {**_allergy("d"), "code": _coded("No se conocen alergias", "716186003")})
    assert [(e["name"], e["details"].get("none_known", False)) for e in _entries(vault)] == [
        ("Not on File", True), ("Not asked", True), ("No known drug allergies (except penicillin)", False),
        ("No se conocen alergias", True)]


def test_quoted_statement_keeps_its_note_and_status(load, vault, tmp_path):
    same = dict(name="No Known Drug Allergies", recordedDate="2020-01-02")
    load(_allergy("a", note=[{"text": "Codeine gives <hives>"}], **same), _allergy("b", clinicalStatus=_state("inactive"), **same),
         _allergy("c", **same))
    page = _page(vault, tmp_path)
    assert page.count("“No Known Drug Allergies”") == 3
    assert "(recorded 2020-01-02; inactive, confirmed)" in page
    assert page.count("Note with it: Codeine gives &lt;hives&gt;") == 1


def test_dstu2_criticality_is_mapped_and_sorted(load, vault, tmp_path):
    load(_allergy("a", "Apple", criticality="CRITL"), _allergy("b", "Zinc", criticality="CRITH"))
    assert [e["details"]["criticality"] for e in _entries(vault)] == ["low", "high"]
    page = _page(vault, tmp_path)
    assert page.index("Zinc") < page.index("Apple") and "CRIT" not in page


# ---------------------------------------------------------------- chat

def test_capture_asks_first_then_records(capture, find, vault):
    said = dict(op="allergy", name="penicillin", allergy_type="allergy", allergen="medication", reaction="rash")
    preview = capture(**said)
    assert preview["needs_confirmation"] and preview["preview"]["reaction"] == "rash" and _entries(vault) == []
    saved = capture(**said, confirm=True)
    assert saved["recorded"] and saved["ref"].startswith("allergy:")
    assert capture(**said, confirm=True)["already_recorded"]
    hit, = find(kinds=["allergy"])["results"]
    assert hit["source"] == "user" and hit["ref"] == saved["ref"]
    more = capture(op="allergy", name="Penicillin", text="as a child", confirm=True)
    assert more["updated"] and more["reaction"] == "rash" and more["note"] == "as a child" and len(_entries(vault)) == 1


@pytest.mark.parametrize("given,approximate,shown", [
    ("2019", False, "2019"), ("2019-05", False, "2019-05"), ("2019-05-03", False, "2019-05-03"),
    ("2019", True, "about 2019"), (None, False, "")])
def test_capture_operation_dates(capture, vault, given, approximate, shown):
    capture(op="procedure", name="hernia repair", confirm=True, approximate=approximate, **({"date": given} if given else {}))
    entry, = _entries(vault, "procedure")
    assert entry["occurred"] == given and history.when_text(entry) == shown


@pytest.mark.parametrize("args,message", [
    ({"date": "around 2019"}, "approximate=true"), ({"date": "2999"}, "in the future"), ({"name": ""}, "give the name"),
    ({"name": "x" * 201}, "at most 200"), ({"name": "", "remove": True}, "give the ref"),
    ({"ref": "procedure:999"}, "no procedure entry"), ({"ref": "allergy:1"}, "no procedure entry")])
def test_capture_refuses_unclear_input(capture, vault, args, message):
    capture(op="allergy", name="latex", confirm=True)
    with pytest.raises(ToolError, match=message):
        capture(**{"op": "procedure", "name": "hernia repair", "confirm": True, **args})
    assert _entries(vault, "procedure") == []


def _everything(vault):
    return [[tuple(r) for r in vault.execute(f"SELECT * FROM {table} ORDER BY 1")]
            for table in ("health_history", "search_doc", "audit_event", "settings")]


@pytest.mark.parametrize("more", [{}, {"confirm": True}, {"confirm": True, "name": "x"}, {"confirm": True, "date": "2001", "text": "gone"}])
def test_the_agent_cannot_remove_an_entry(capture, vault, more):
    """A tool can't tell whether a confirmation came from the user, so remove only names the command to type."""
    ref = capture(op="allergy", name="penicillin", reaction="anaphylaxis", confirm=True)["ref"]
    before = _everything(vault)
    reply = capture(op="allergy", ref=ref, remove=True, **more)
    assert reply["removed"] is False and reply["user_command"] == f"/caduceus remove {ref}"
    assert reply["preview"]["name"] == "penicillin" and "needs_confirmation" not in reply
    assert _everything(vault) == before


def test_only_the_typed_command_removes_and_only_after_confirm(capture, find, fake_ctx, vault):
    ref = capture(op="allergy", name="penicillin", reaction="hives", date="2019", confirm=True)["ref"]
    capture(op="allergy", name="latex", confirm=True)
    before = _everything(vault)
    asked = tools.command(fake_ctx, f"remove {ref}")
    assert "penicillin" in asked and "hives" in asked and "2019" in asked and f"/caduceus remove {ref} confirm " in asked
    for wrong in ("remove", f"remove {ref} yes", f"remove {ref} confirm now", "remove allergy:99 confirm", "remove procedure:1 confirm",
                  "remove 1 confirm", "remove allergy:1x confirm", "remove allergy: confirm", "remove medication:1 confirm",
                  f"remove {ref} confirm", f"remove {ref} confirm AAAAAA", f"remove {ref} confirm {asked[-6:]} x"):
        assert not tools.command(fake_ctx, wrong).startswith("Removed")
    assert _everything(vault) == before  # cancelled or mistyped: the original stays as it was
    assert with_code(lambda line: tools.command(fake_ctx, line), f"remove {ref}").startswith("Removed.")
    assert [e["name"] for e in _entries(vault)] == ["latex"] and find(query="penicillin")["results"] == []
    assert tuple(vault.execute("SELECT actor, action, detail_json FROM audit_event ORDER BY id DESC").fetchone()) == (
        "user", "allergy_removed", json.dumps({"ref": ref}))


def test_a_code_is_good_once_for_what_was_shown_and_not_for_long(capture, fake_ctx, vault, monkeypatch):
    """Only someone who has seen the preview can confirm: "confirm" alone, a guess or an old code must not delete."""
    say = lambda line: tools.command(fake_ctx, line)
    code = lambda text: text[-6:]
    ref = capture(op="allergy", name="penicillin", confirm=True)["ref"]
    first = code(say(f"remove {ref}"))
    assert "not valid" in say(f"remove {ref} confirm {'AAAAAA' if first != 'AAAAAA' else 'BBBBBB'}")
    assert "not valid" in say(f"remove {ref} confirm {first}")  # a wrong guess ends the open code
    shown = code(say(f"remove {ref}"))
    capture(op="allergy", ref=ref, name="latex", confirm=True)  # the agent corrects it before the user confirms
    assert "not valid" in say(f"remove {ref} confirm {shown}") and [e["name"] for e in _entries(vault)] == ["latex"]
    late = code(say(f"remove {ref}"))
    now = ops.time.monotonic()
    with monkeypatch.context() as later:
        later.setattr(ops.time, "monotonic", lambda: now + 601)
        assert "not valid" in say(f"remove {ref} confirm {late}")
    good = code(say(f"remove {ref}"))
    assert say(f"remove {ref} confirm {good.lower()}").startswith("Removed.")
    again = capture(op="allergy", name="nickel", confirm=True)["ref"]  # may get the same number
    assert not say(f"remove {again} confirm {good}").startswith("Removed.") and [e["name"] for e in _entries(vault)] == ["nickel"]


def test_one_code_does_not_open_another_door(capture, fake_ctx, data_dir):
    say = lambda line: tools.command(fake_ctx, line)
    one, two = (capture(op="allergy", name=n, confirm=True)["ref"] for n in ("penicillin", "latex"))
    code = say(f"remove {one}")[-6:]
    assert not say(f"remove {two} confirm {code}").startswith("Removed") and not say(f"erase confirm {code}").startswith("Erased")
    for line in ("erase confirm", "erase confirm AAAAAA"):
        assert "cannot be undone" in say(line) and (data_dir / "vault.db").exists()
    open_code = say("erase")[-6:]
    say(f"erase confirm {'AAAAAA' if open_code != 'AAAAAA' else 'BBBBBB'}")
    assert "not valid" in say(f"erase confirm {open_code}")  # a wrong guess ended it
    last = say("erase")[-6:]
    assert say(f"erase confirm {last}").startswith("Erased")
    capture(op="allergy", name="nickel", confirm=True)
    assert "not valid" in say(f"erase confirm {last}") and (data_dir / "vault.db").exists()  # used once, also for a new vault


def test_an_entry_recorded_while_an_empty_vault_is_erased_stays(capture, fake_ctx, data_dir, monkeypatch):
    """The first look finds nothing to erase, and before the second one something is saved."""
    capture(op="allergy", name="penicillin", confirm=True)
    looks, real = [], ops._erase_targets
    monkeypatch.setattr(ops, "_erase_targets", lambda root: looks.append(1) or ([] if len(looks) == 1 else real(root)))
    for line in ("erase confirm AAAAAA", "erase confirm"):
        looks.clear()
        assert "cannot be undone" in tools.command(fake_ctx, line) and (data_dir / "vault.db").exists()


def test_earlier_versions_follow_the_row_they_are_read_from(capture, vault):
    """The entry can change between two reads: what it says now decides whether its past is shown."""
    ref = capture(op="procedure", name="small operation", confirm=True)["ref"]
    capture(op="procedure", ref=ref, text="vasectomy", confirm=True)
    capture(op="procedure", ref=ref, text="nothing special", confirm=True)
    assert len(ops._earlier_versions(vault, Policy(), "procedure", ref)["earlier_versions"]) == 2
    assert ops._earlier_versions(vault, STANDARD, "procedure", ref) == {}


def test_erasing_nothing_while_a_job_runs_says_so(fake_ctx, monkeypatch):
    from contextlib import contextmanager

    monkeypatch.setattr(ops.jobs, "erasing", contextmanager(lambda: iter([False])))
    monkeypatch.setattr(ops, "_erase_targets", lambda root: [])
    assert "still running" in tools.command(fake_ctx, "erase confirm")


@pytest.mark.parametrize("damage", ["{", "[1]", None])
def test_a_damaged_vault_can_still_be_erased(load, capture, fake_ctx, vault, data_dir, damage):
    capture(op="allergy", name="penicillin", confirm=True)
    if damage is None:
        vault.execute("DROP TABLE health_history")
    else:
        load({"resourceType": "Observation", "id": "o1", "status": "final", "code": {"text": "Glucose"},
              "effectiveDateTime": "2024-01-02", "valueQuantity": {"value": 95, "unit": "mg/dL"}})
        assert vault.execute("UPDATE observation SET raw_json=?", (damage,)).rowcount == 1
    vault.commit()
    say = lambda line: tools.command(fake_ctx, line)
    assert "confirm" in say("erase") and (data_dir / "vault.db").exists()
    assert with_code(say, "erase").startswith("Erased") and not (data_dir / "vault.db").exists()


def test_the_command_leaves_imported_and_hidden_entries_alone(load, capture, find, fake_ctx, vault):
    load(_allergy())
    imported = find(kinds=["allergy"])["results"][0]["ref"]
    assert "imported file" in with_code(lambda line: tools.command(fake_ctx, line), f"remove {imported}")
    hidden = capture(op="procedure", name="vasectomy", confirm=True)["ref"]
    fake_ctx.config["privacy_level"] = "standard"
    reply = with_code(lambda line: tools.command(fake_ctx, line), f"remove {hidden}")
    assert "privacy settings hide" in reply and "vasectomy" not in reply
    assert len(_entries(vault)) == 1 and len(_entries(vault, "procedure")) == 1


def test_a_correction_keeps_every_earlier_version_until_the_user_removes_it(capture, find, fake_ctx, vault):
    ref = capture(op="allergy", name="penicillin", reaction="anaphylaxis", date="2019", confirm=True)["ref"]
    assert "earlier_versions" not in find(ref=ref)
    first = capture(op="allergy", ref=ref, name="amoxicillin", reaction="rash", confirm=True)
    assert first["previous"]["name"] == "penicillin" and first["previous"]["reaction"] == "anaphylaxis"
    capture(op="allergy", ref=ref, date="2020", confirm=True)
    capture(op="allergy", ref=ref, date="2020", confirm=True)  # nothing new
    versions = find(ref=ref)["earlier_versions"]
    assert [(v["name"], v["reaction"], v["date"]) for v in versions] == [("penicillin", "anaphylaxis", "2019"), ("amoxicillin", "rash", "2019")]
    assert all(v["recorded"] for v in versions)
    assert [e["name"] for e in _entries(vault)] == ["amoxicillin"]  # one entry, in its newest version
    assert "penicillin" not in str(find(kinds=["allergy"])["results"])
    with_code(lambda line: tools.command(fake_ctx, line), f"remove {ref}")
    assert "penicillin" not in str(_everything(vault))


def test_undo_puts_back_exactly_what_a_correction_changed_or_added(capture, find, vault):
    ref = capture(op="allergy", name="penicillin", confirm=True)["ref"]
    with pytest.raises(ToolError, match="nothing to undo"):
        capture(op="allergy", ref=ref, undo=True, confirm=True)
    with pytest.raises(ToolError, match="give the ref"):
        capture(op="allergy", name="penicillin", undo=True)
    first = _entries(vault)[0]
    capture(op="allergy", ref=ref, reaction="anaphylaxis", date="2019", text="told by phone", confirm=True)
    before = _everything(vault)
    asked = capture(op="allergy", ref=ref, undo=True)
    assert asked["needs_confirmation"] and "reaction" not in asked["preview"] and asked["stored"]["reaction"] == "anaphylaxis"
    assert _everything(vault) == before
    done = capture(op="allergy", ref=ref, undo=True, reaction="ignored", confirm=True)
    now = _entries(vault)[0]
    assert done["updated"] and [now[k] for k in ("name", "occurred", "details")] == [first[k] for k in ("name", "occurred", "details")]
    assert "anaphylaxis" not in str(find(kinds=["allergy"])["results"])
    capture(op="allergy", ref=ref, undo=True, confirm=True)  # an undo can be undone
    assert _entries(vault)[0]["details"]["reaction"] == "anaphylaxis" and len(find(ref=ref)["earlier_versions"]) == 3


def test_an_earlier_version_about_a_hidden_subject_hides_the_entry(capture, find, fake_ctx):
    ref = capture(op="procedure", name="vasectomy", confirm=True)["ref"]
    capture(op="procedure", ref=ref, name="small operation", confirm=True)
    assert find(ref=ref)["earlier_versions"][0]["name"] == "vasectomy"
    fake_ctx.config["privacy_level"] = "standard"
    assert "vasectomy" not in str(find(ref=ref)) and find(kinds=["procedure"])["results"] == []


def test_a_changed_dose_keeps_the_old_one_on_record(capture, vault):
    capture(op="medication", drug="metformin", date="2024-01-02", dose="500 mg", confirm=True)
    assert capture(op="medication", drug="metformin", date="2024-01-02", dose="850 mg", confirm=True)["previous_dose"] == "500 mg"
    kept = json.loads(vault.execute("SELECT detail_json FROM audit_event ORDER BY id DESC").fetchone()[0])
    assert kept["replaced"]["dose"] == "500 mg" and kept["dose"] == "850 mg"


def test_correct_and_remove_own_entry(capture, find, fake_ctx, vault):
    ref = capture(op="procedure", name="hernia repair", date="2018", approximate=True, body_site="left", confirm=True)["ref"]
    asked = capture(op="procedure", ref=ref, date="2019")
    assert asked["action"] == "correct" and asked["stored"]["date"] == "2018" and asked["preview"]["date"] == "2019"
    assert history.when_text(_entries(vault, "procedure")[0]) == "about 2018"
    fixed = capture(op="procedure", ref=ref, date="2019", confirm=True)
    assert fixed["updated"] and fixed["ref"] == ref and fixed["body_site"] == "left" and "approximate" not in fixed
    assert find(kinds=["procedure"])["results"][0]["date"] == "2019"
    assert with_code(lambda line: tools.command(fake_ctx, line), f"remove {ref}").startswith("Removed.")
    assert find(query="hernia")["results"] == [] and _entries(vault, "procedure") == []
    assert "hernia" not in str([tuple(r) for r in vault.execute("SELECT * FROM audit_event")])


def test_adding_a_known_allergy_previews_a_correction(capture, fake_ctx, vault):
    ref = capture(op="allergy", name="penicillin", reaction="anaphylaxis", confirm=True)["ref"]
    asked = capture(op="allergy", name="Penicillin", reaction="rash")
    assert asked["action"] == "correct" and asked["stored"]["reaction"] == "anaphylaxis"
    assert asked["preview"]["reaction"] == "rash" and _entries(vault)[0]["details"]["reaction"] == "anaphylaxis"
    assert capture(op="allergy", name="Penicillin", reaction="rash", confirm=True)["ref"] == ref
    capture(op="allergy", name="sertraline", reaction="tremor", confirm=True)
    fake_ctx.config["privacy_level"] = "standard"  # a hidden entry is never mentioned
    hidden = capture(op="allergy", name="Sertraline")
    assert hidden["action"] == "add" and "stored" not in hidden and "tremor" not in str(hidden)
    assert set(capture(op="allergy", name="Sertraline", text="again", confirm=True)) == {"saved", "note"}
    assert _entries(vault)[1]["details"] == {"reaction": "tremor", "note": "again"}


def test_search_counts_what_the_limit_left_out(load, capture, find):
    load(*[_allergy(f"a{i}", f"Substance {i}") for i in range(28)], _allergy("s", "Sertraline"))
    listed = find(kinds=["allergy"], limit=25)
    assert len(listed["results"]) == 25 and listed["not_listed"] == 4
    assert find(query="substance", kinds=["allergy"], limit=2)["not_listed"] == 26
    assert "not_listed" not in find(query="sertraline", kinds=["allergy"])


def test_hidden_entries_are_not_counted_as_left_out(load, find, fake_ctx):
    load(_allergy("a", "Nickel"), _allergy("b", "Sertraline"))
    fake_ctx.config["privacy_level"] = "standard"
    listed = find(kinds=["allergy"], limit=1)
    assert listed["withheld"] == 1 and "not_listed" not in listed


def test_correction_never_merges_two_entries(capture, vault):
    capture(op="allergy", name="latex", confirm=True)
    ref = capture(op="allergy", name="nickel", confirm=True)["ref"]
    with pytest.raises(ToolError, match="already has this name"):
        capture(op="allergy", ref=ref, name="Latex", confirm=True)
    assert [e["name"] for e in _entries(vault)] == ["latex", "nickel"]


def test_imported_entries_cannot_be_changed_in_chat(load, capture, find):
    load(_allergy())
    for change in ({"name": "x"}, {"remove": True}):
        with pytest.raises(ToolError, match="imported records"):
            capture(op="allergy", ref=find(kinds=["allergy"])["results"][0]["ref"], confirm=True, **change)


def test_user_says_no_known_allergies(capture, vault, tmp_path):
    ref = capture(op="allergy", name="no known allergies", confirm=True)["ref"]
    assert "You said “no known allergies” (recorded " in _page(vault, tmp_path)
    assert "none_known" not in capture(op="allergy", ref=ref, name="latex")["preview"]
    assert "none_known" not in capture(op="allergy", ref=ref, name="latex", confirm=True)
    assert "You said" not in _page(vault, tmp_path)


# ---------------------------------------------------------------- brief

def test_brief_with_nothing_recorded_says_so(vault, tmp_path, capture):
    def check(page):
        assert "No allergies or intolerances are recorded in Caduceus. That doesn't mean there are none." in page
        assert "No operations or procedures are recorded in Caduceus. That doesn't mean there are none." in page
    check(_page(vault, tmp_path))
    capture(op="medication", drug="metformin", event="start", date="2026-01-02", confirm=True)
    check(_page(vault, tmp_path))


def test_an_allergy_told_only_to_the_journal_is_pointed_out(capture, vault, tmp_path):
    """The brief said that no allergy is recorded while a journal note told of one."""
    said = capture(op="journal", text="I am ALLERGIC to penicillin, I get a rash", date="2026-03-10")
    assert said["saved"] and "op=allergy" in said["note"]
    assert "note" not in capture(op="journal", text="Slept well", date="2026-03-11")
    page = _page(vault, tmp_path)
    assert "mentions an allergy or intolerance on 2026-03-10. It may" in page and "rash" not in page
    capture(op="allergy", name="penicillin", confirm=True)  # the note may name a second one: it stays pointed out
    assert "on 2026-03-10. It may" in _page(vault, tmp_path)
    for day in range(1, 6):
        capture(op="journal", text="Lactose intolerance is worse", date=f"2026-04-0{day}")
    assert "on 2026-04-03, 2026-04-04, 2026-04-05 and 3 earlier. It may" in _page(vault, tmp_path)


@pytest.mark.parametrize("text,hidden", [
    ("A latex allergy during the pregnancy", "reproductive"),
    ("Carrier of cystic fibrosis, and a latex allergy during the pregnancy", "reproductive"),  # a second topic
    ("Alergic to latex", "wellness")])
def test_a_hidden_note_about_an_allergy_is_not_pointed_out(capture, fake_ctx, vault, tmp_path, text, hidden):
    capture(op="journal", text=text, date="2026-03-09")
    assert "Your journal mentions" in _page(vault, tmp_path)
    fake_ctx.config["hidden_categories"] = [hidden]
    said = capture(op="journal", text=text, date="2026-03-10")
    assert "privacy settings hide" in said["note"] and "op=allergy" not in said["note"]
    assert "Your journal mentions" not in _page(vault, tmp_path, ops.policy_for(fake_ctx))


def test_hidden_records_keep_the_note_about_an_allergy_out_of_the_brief(capture, fake_ctx, vault, tmp_path):
    fake_ctx.config["hidden_categories"] = ["records"]
    capture(op="journal", text="Allergic to latex", date="2026-03-10")
    assert "Your journal mentions" not in _page(vault, tmp_path, ops.policy_for(fake_ctx))


def test_brief_sections_and_matching_medication(load, capture, vault, tmp_path):
    load(_allergy("a", category=["medication"], reaction=[{"manifestation": [_coded("Hives")]}]),
         _allergy("b", category=["medication"], reaction=[{"manifestation": [_coded("Hives")]}], recordedDate="2020-01-01"),
         _allergy("c", "Egg", category=["food"]), _procedure(performedDateTime="2019-05"),
         _procedure("p2", "Knee arthroscopy", performedDateTime="2021"))
    for drug in ("penicillin v potassium 500 mg", "egg extract", "metformin"):
        capture(op="medication", drug=drug, event="start", date="2026-01-02", confirm=True)
    page = _page(vault, tmp_path)
    heads = ["Allergies and intolerances", "Medications", "Operations and procedures"]
    assert sorted(heads, key=page.index) == heads
    allergies = page[page.index(heads[0]):page.index("<h2>Medications")]
    table, both = allergies.split("On both lists")
    assert table.count("Penicillin") == 1 and "not known; recorded 2020-01-01" in table and "Health records" in table
    assert "Penicillin (Hives; active, confirmed)</td><td>Penicillin v potassium 500 mg" in both
    assert "Egg" not in both and "Metformin" not in both
    assert page.index("Knee arthroscopy") < page.index("Hernia repair")
    for advice in ("should", "avoid", "do not take", "stop taking"):
        assert advice not in allergies.lower()


def test_stopped_medication_is_not_matched(load, capture, vault, tmp_path):
    load(_allergy())
    capture(op="medication", drug="penicillin v", event="start", date="2026-01-02", confirm=True)
    capture(op="medication", drug="penicillin v", event="stop", date="2026-01-12", confirm=True)
    assert "On both lists" not in _page(vault, tmp_path)


@pytest.mark.parametrize("name,category,medication,paired", [
    ("Penicillins", None, "penicillin v potassium", True), ("Allergy to penicillin (finding)", None, "penicillin v", True),
    ("Drug allergy: penicillin", None, "penicillin v", True), ("Adalimumab", ["biologic"], "adalimumab", True),
    ("Aspirin", None, "aspirin 81 mg", True), ("Milk", ["food"], "milk thistle", False),
    ("Red", ["environment"], "red yeast rice", False), ("Milk", None, "milk thistle", True),
    ("Penicillin", None, "amoxicillin", False)])
def test_allergy_and_medication_names(load, capture, vault, tmp_path, name, category, medication, paired):
    load(_allergy(name=name, **({"category": category} if category else {})))
    capture(op="medication", drug=medication, event="start", date="2026-01-02", confirm=True)
    assert ("On both lists" in _page(vault, tmp_path)) is paired


def test_brief_escapes_text(load, vault, tmp_path):
    load(_allergy(name="<script>x</script>", note=[{"text": "<b>n</b>"}]), {**_allergy("n"), "code": _coded("None <i>")})
    page = _page(vault, tmp_path)
    assert "<script>" not in page and "<b>n" not in page and "<i>" not in page


# ---------------------------------------------------------------- privacy

SENSITIVE = [
    _procedure("s1", "Cesarean section"), _procedure("s2", "Laparotomy", reasonCode=[_coded("Endometriosis")]),
    _procedure("s3", "Counselling", reasonCode=[{"coding": [{"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "F32.1"}]}]),
    {**_procedure("s4"), "code": {"coding": [{"system": "http://www.ama-assn.org/go/cpt", "code": "59510"}]}},
    _allergy("s5", "Sertraline"), _allergy("s6", "Latex", note=[{"text": "found during pregnancy"}])]


def test_standard_level_hides_sensitive_entries_everywhere(load, vault, tmp_path, fake_ctx, find):
    load(*SENSITIVE, _allergy("ok", "Nickel"), _procedure("ok2", "Appendectomy"))
    assert len(find(kinds=["allergy", "procedure"])["results"]) == 8
    fake_ctx.config["privacy_level"] = "standard"
    listed = find(kinds=["allergy", "procedure"])
    assert {r["title"] for r in listed["results"]} == {"Nickel", "Appendectomy"} and listed["withheld"] == 6
    for word in ("cesarean", "sertraline", "59510"):
        assert find(query=word)["results"] == []
    for row in vault.execute("SELECT kind, id FROM health_history WHERE category<>'records'").fetchall():
        assert find(ref=f"{row['kind']}:{row['id']}")["withheld"] is True
    page = _page(vault, tmp_path, STANDARD)
    assert "6 items hidden by your privacy settings" in page and "Nickel" in page and "Appendectomy" in page
    assert not any(word in page for word in ("Cesarean", "Laparotomy", "Counselling", "59510", "Sertraline", "Latex"))


@pytest.mark.parametrize("hidden", ["records", "reproductive"])
def test_hidden_category_never_reads_as_none_recorded(load, vault, tmp_path, find, fake_ctx, hidden):
    load(_procedure("s1", "Cesarean section"))
    fake_ctx.config["hidden_categories"] = [hidden]
    assert find(kinds=["procedure"]) | {"scope_note": 0, "note": 0} == {
        "query": "", "results": [], "match": "browse", "withheld": 1, "withheld_note": "hidden by your privacy settings",
        "scope_note": 0, "note": 0}
    page = _page(vault, tmp_path, ops.policy_for(fake_ctx))
    assert "No operations" not in page and "Cesarean" not in page
    assert "<h2>Operations and procedures</h2><p class='note'>1 entry here is hidden by your privacy settings.</p>" in page
    # With records hidden, the lab section counts once too, as before.
    assert f"{'2 items' if hidden == 'records' else '1 item'} hidden by your privacy settings" in page


@pytest.mark.parametrize("name", ["C section", "Caesarian", "Caesarean delivery", "Spontaneous vaginal birth", "Labor and delivery",
                                  "Labour & delivery", "Amniocentesis", "Fetal monitoring", "Foetal monitoring"])
def test_birth_and_pregnancy_procedures_are_reproductive(load, vault, name):
    load(_procedure(name=name))
    assert vault.execute("SELECT category FROM health_history").fetchone()[0] == "reproductive"


def test_section_says_entries_are_hidden_beside_a_statement(load, vault, tmp_path):
    load(_allergy("a", "No Known Allergies"), _allergy("b", "Sertraline"), _allergy("c", "Lithium"))
    page = _page(vault, tmp_path, STANDARD)
    allergies = page[page.index("<h2>Allergies"):page.index("<h2>Medications")]
    assert "2 entries here are hidden by your privacy settings." in allergies and "“No Known Allergies”" in allergies
    assert "Sertraline" not in page and "Lithium" not in page


def test_second_topic_in_the_words_is_checked_on_read(load, find, fake_ctx):
    load(_procedure(name="Cesarean section", note=[{"text": "Panic disorder noted"}]))
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    assert find(kinds=["procedure"])["withheld"] == 1


@pytest.mark.parametrize(("resource", "topics"), [
    (_procedure(name="Vasectomy", note=[{"text": "Bipolar disorder"}]), ("mental_health", "reproductive")),
    (_procedure(name="Counselling", code=_coded("Counselling", "90791", "http://www.ama-assn.org/go/cpt"),
                note=[{"text": "Pregnancy"}]), ("mental_health", "reproductive")),
    (_allergy(name="Sertraline", note=[{"text": "Pregnancy"}]), ("mental_health", "reproductive"))])
def test_hiding_any_topic_of_an_entry_hides_it(load, find, vault, tmp_path, fake_ctx, resource, topics):
    load(resource)
    kind = history.KINDS[resource["resourceType"]]
    for topic in topics:
        fake_ctx.config["hidden_categories"] = [topic]
        assert find(kinds=[kind])["withheld"] == 1, topic
        assert resource["code"]["text"] not in _page(vault, tmp_path, ops.policy_for(fake_ctx))
    fake_ctx.config["hidden_categories"] = ["cancer_risk"]
    assert len(find(kinds=[kind])["results"]) == 1


@pytest.mark.parametrize(("resource", "topic"), [
    (_allergy(name="Latex", note=[{"text": "Hives during my C section"}]), "reproductive"),
    (_procedure(name="Medication review", note=[{"text": "on sertraline"}]), "mental_health"),
    (_procedure(name="Wound care", reasonCode=[_coded("Cesarean wound")]), "reproductive"),
    (_procedure(name="Dressing change", note=[{"text": "Following tubal\nligation"}]), "reproductive"),
    (_allergy(name="Nickel plate", note=[{"text": "electroconvulsive\u00a0therapy, transcranial\n magnetic"}]), "mental_health"),
    (_procedure(code={"text": "Delivery", "coding": [{"code": "x1", "display": "Cesarean section"}]}), "reproductive")])
def test_an_operation_or_drug_named_anywhere_counts(load, find, vault, tmp_path, fake_ctx, resource, topic):
    load(resource, _allergy("ok", "Nickel"), _procedure("ok2", "Appendectomy"))
    fake_ctx.config["hidden_categories"] = [topic]
    listed = find(kinds=["allergy", "procedure"])
    assert {r["title"] for r in listed["results"]} == {"Nickel", "Appendectomy"} and listed["withheld"] == 1
    assert resource["code"]["text"] not in _page(vault, tmp_path, ops.policy_for(fake_ctx))


@pytest.mark.parametrize("again", ["merged", "changed"])
def test_topics_of_merged_and_replaced_records_are_kept(load, find, fake_ctx, vault, again):
    load(_procedure("p1", reasonCode=[_coded("Pregnancy")]))
    if again == "merged":  # another record of the same operation, for another reason
        load(_procedure("p2", reasonCode=[_coded("Bipolar disorder")]))
    else:  # the same record, corrected
        load(_procedure("p1", reasonCode=[_coded("Bipolar disorder")], performedDateTime="2020"))
    assert len(_entries(vault, "procedure")) == 1
    for topic in ("mental_health", "reproductive"):
        fake_ctx.config["hidden_categories"] = [topic]
        assert find(kinds=["procedure"])["withheld"] == 1, topic
    fake_ctx.config["hidden_categories"] = []
    assert len(find(kinds=["procedure"])["results"]) == 1


def test_hidden_capture_says_nothing_back(capture, fake_ctx, vault):
    ref = capture(op="procedure", name="vasectomy", confirm=True)["ref"]
    fake_ctx.config["privacy_level"] = "standard"
    for args in ({"name": "vasectomy"}, {"name": "tubal ligation"}):
        reply = capture(op="procedure", confirm=True, **args)
        assert set(reply) == {"saved", "note"} and args["name"] not in str(reply)
    for args in ({"remove": True}, {"name": "x"}, {"confirm": True, "remove": True}):
        assert capture(op="procedure", ref=ref, **args) == {"withheld": True, "reason": "hidden by your privacy settings"}
    assert len(_entries(vault, "procedure")) == 2


def test_a_changed_record_stays_sensitive(load, vault):
    load(_procedure(reasonCode=[_coded("Pregnancy")]))
    load(_procedure(performedDateTime="2020"))
    assert [r["category"] for r in vault.execute("SELECT category FROM health_history")] == ["reproductive"]


def test_adding_to_a_hidden_entry_does_not_show_it(capture, find, fake_ctx):
    ref = capture(op="allergy", name="Nickel", reaction="anaphylaxis", text="Pregnancy", confirm=True)["ref"]
    fake_ctx.config["hidden_categories"] = ["reproductive"]
    for text in ("Bipolar disorder", "from a watch strap"):  # another topic, then none
        saved = capture(op="allergy", name="Nickel", text=text, confirm=True)
        assert "hide this entry" in saved["note"] and "anaphylaxis" not in str(saved)
        assert find(kinds=["allergy"])["results"] == [] and find(ref=ref)["withheld"] is True
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    assert find(kinds=["allergy"])["withheld"] == 1
    fake_ctx.config["hidden_categories"] = []
    assert find(kinds=["allergy"])["results"][0]["title"] == "Nickel"


def test_hidden_medication_is_never_named_beside_an_allergy(load, capture, vault, tmp_path):
    load(_allergy(category=["medication"]))
    capture(op="medication", drug="penicillin v", event="start", date="2026-01-02", confirm=True)
    page = _page(vault, tmp_path, Policy(hidden=frozenset({"medication"})))
    assert "On both lists" not in page and "enicillin v" not in page and "Penicillin" in page


# ---------------------------------------------------------------- erase, demo, upgrade, replay, rollback

def test_counts_erase_and_demo(load, capture, fake_ctx, vault, data_dir):
    capture(op="allergy", name="latex", confirm=True)
    assert "1 allergy or operation entries" in ops.command(fake_ctx, "demo")
    load(_procedure())
    preview = ops.command(fake_ctx, "erase")
    assert "1 allergies or intolerances, 1 operations or procedures" in preview
    vault.close()
    assert with_code(lambda line: ops.command(fake_ctx, line), "erase").startswith("Erased") and not (data_dir / "vault.db").exists()


@pytest.fixture
def old_version(tmp_path, monkeypatch):
    """What 0.10.0 differs in here: no table, no kinds, both resource types ignored, replay version 1."""
    schema = tmp_path / "old-schema"
    shutil.copytree(db.SCHEMA, schema)
    (schema / "vault" / "50_history.sql").unlink()

    def apply(patch):
        patch.setattr(db, "SCHEMA", schema)
        patch.setattr(search, "KINDS", search.KINDS[:-2])
        patch.setattr(replay, "REPLAY_VERSION", "1")
        ingest = fhir.ingest

        def ignoring(vault, document, *args, **kwargs):
            entries = [e for e in document["entry"] if e["resource"]["resourceType"] not in history.KINDS]
            return ingest(vault, {**document, "entry": entries}, *args, **kwargs)
        patch.setattr(fhir, "ingest", ignoring)
    return apply


def test_upgrade_in_place_replay_and_rollback(tmp_path, monkeypatch, fake_ctx, old_version, data_dir):
    path = tmp_path / "old.json"
    path.write_text(json.dumps(_bundle(_allergy(), _procedure(performedDateTime="2019"), _allergy("nka", "No known food allergies"),
                                       {"resourceType": "Condition", "id": "c", "code": _coded("Asthma"), "onsetDateTime": "2010"})))
    with monkeypatch.context() as patch:
        old_version(patch)
        vault = db.open_vault(data_dir / "vault.db")
        src = sources.store_source(vault, path, "fhir")[0]
        assert fhir.import_fhir(vault, src).status == "succeeded"
        assert not vault.execute("SELECT 1 FROM sqlite_master WHERE name='health_history'").fetchone()
        vault.close()
    capture = lambda **args: ops.capture_tool(fake_ctx, args)
    unread, call = replay.UNREAD, lambda **args: ops.search_tool(fake_ctx, args)
    brief = lambda: open(capture(op="brief")["path"], encoding="utf-8").read()
    assert unread in call(kinds=["allergy"])["note"] and unread in call(query="hernia")["note"]
    assert brief().count(unread) == 2  # both sections, beside "none are recorded"
    assert "note" not in call(query="asthma")
    settings = capture(op="settings")  # the first open after the update adds the table
    assert settings["clinical_replay"] == {"needed": True} and settings["counts"]["allergies"] == 0
    assert capture(op="replay")["added"] == {"condition": 0, "observation": 0, "report": 0, "allergy": 1, "procedure": 1,
                                             "no_known_allergies": 1}
    assert capture(op="replay")["status"] == "nothing_to_replay"
    assert unread not in brief() and "note" not in call(kinds=["allergy"])
    assert unread not in call(query="nothing like this")["note"]
    assert ops.search_tool(fake_ctx, {"kinds": ["procedure"]})["results"][0]["date"] == "2019"
    vault = db.open_vault(data_dir / "vault.db")
    before = [tuple(r) for r in vault.execute("SELECT * FROM health_history")]
    assert fhir.import_fhir(vault, src).status == "skipped"
    vault.close()
    with monkeypatch.context() as patch:
        old_version(patch)
        vault = db.open_vault(data_dir / "vault.db")
        assert search.search(vault, "asthma", policy=Policy())["results"]
        assert vault.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        vault.close()
    vault = db.open_vault(data_dir / "vault.db")
    assert [tuple(r) for r in vault.execute("SELECT * FROM health_history")] == before
    vault.close()


def test_replay_respects_later_retraction_and_existing_rows(vault, load, monkeypatch, old_version):
    with monkeypatch.context() as patch:
        old_version(patch)
        load(_allergy(), _allergy("b", "Latex"), _procedure())
    with db.write_txn(vault):
        vault.execute("DELETE FROM settings WHERE key='clinical_replay'")
        vault.execute("UPDATE import_run SET started_at='2020-01-01T00:00:00Z',finished_at='2020-01-01T00:00:01Z'")
    load(_allergy(verificationStatus=_state("entered-in-error")), _procedure(status="not-done"), _allergy("b", "Latex"))
    before = [tuple(r) for r in vault.execute("SELECT * FROM health_history")]
    result = replay.replay(vault)
    assert result["status"] == "done" and result["added"] == {"condition": 0, "observation": 0, "report": 0}
    assert [tuple(r) for r in vault.execute("SELECT * FROM health_history")] == before and len(before) == 1


@pytest.mark.parametrize("systems", [("urn:clinic-a", "urn:clinic-b"), (None, None), ("urn:clinic-a", None)])
def test_two_clinics_with_the_same_local_id_and_code_keep_both(load, vault, systems):
    first, second = (_allergy("1", code={"text": name, "coding": [{"code": "100", "display": name, **({"system": s} if s else {})}]})
                     for name, s in zip(("Penicillin", "Latex"), systems))
    load(first)
    load(second)
    assert {e["name"] for e in _entries(vault)} == {"Penicillin", "Latex"}
    load({**second, "verificationStatus": _state("entered-in-error")})
    assert [e["name"] for e in _entries(vault)] == ["Penicillin"]


def test_a_record_split_from_a_merged_row_keeps_its_topics(load, find, fake_ctx, vault):
    load(_procedure("a", reasonCode=[_coded("Pregnancy")]))
    load(_procedure("b"))
    load(_procedure("a", performedDateTime="2019"))  # corrected, and the reason is gone
    assert len(_entries(vault, "procedure")) == 2
    fake_ctx.config["hidden_categories"] = ["reproductive"]
    assert find(kinds=["procedure"])["withheld"] == 2


def test_replay_keeps_the_topics_of_a_record_already_stored(vault, load, find, fake_ctx, monkeypatch, old_version):
    with monkeypatch.context() as patch:
        old_version(patch)
        load(_procedure(reasonCode=[_coded("Bipolar disorder")]))
    with db.write_txn(vault):
        vault.execute("DELETE FROM settings WHERE key='clinical_replay'")
        vault.execute("UPDATE import_run SET started_at='2020-01-01T00:00:00Z',finished_at='2020-01-01T00:00:01Z'")
    load(_procedure("p2"))  # the same operation from another record, without the reason
    assert replay.replay(vault)["status"] == "done" and len(_entries(vault, "procedure")) == 1
    fake_ctx.config["hidden_categories"] = ["mental_health"]
    assert find(kinds=["procedure"])["withheld"] == 1


def test_replay_keeps_every_record_that_states_an_entry(vault, load, monkeypatch, old_version):
    with monkeypatch.context() as patch:
        old_version(patch)
        load(_allergy("a"))
    with db.write_txn(vault):
        vault.execute("DELETE FROM settings WHERE key='clinical_replay'")
        vault.execute("UPDATE import_run SET started_at='2020-01-01T00:00:00Z',finished_at='2020-01-01T00:00:01Z'")
    load(_allergy("b"))
    assert replay.replay(vault)["status"] == "done" and len(_entries(vault)) == 1
    load(_allergy("b", verificationStatus=_state("entered-in-error")))
    assert [e["name"] for e in _entries(vault)] == ["Penicillin"]  # record a still states it
    load(_allergy("a", verificationStatus=_state("entered-in-error")))
    assert _entries(vault) == []


def test_a_fresh_export_works_when_replay_is_blocked(vault, load, monkeypatch, old_version):
    with monkeypatch.context() as patch:
        old_version(patch)
        old = load(_allergy())
    sources.source_file(vault, sources.get_source(vault, old.source_id)).unlink()
    with db.write_txn(vault):
        vault.execute("DELETE FROM settings WHERE key='clinical_replay'")
    assert replay.replay(vault)["status"] == "blocked"
    assert load(_allergy(), _procedure()).counts["allergy"] == 1


def test_schema_is_plain_sqlite(vault):
    with pytest.raises(sqlite3.IntegrityError):
        vault.execute("INSERT INTO health_history(kind,name,source,dedupe_key,created_at) VALUES ('x','n','user','k','t')")
