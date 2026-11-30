"""Regression tests for dated copies of synthetic FHIR Conditions (#39)."""
import json

from caduceus.health import fhir


def _condition(name, *, onset=None, clinical="active"):
    resource = {
        "resourceType": "Condition",
        "id": "c1",
        "code": {"text": name, "coding": [{"system": "http://example.org/synthetic", "code": "X1"}]},
        "recordedDate": "2024-06-01",
        "clinicalStatus": {"coding": [{"code": clinical}]},
        "verificationStatus": {"coding": [{"code": "confirmed"}]},
    }
    if onset is not None:
        resource["onsetDateTime"] = onset
    return resource


def _conflicting_transition(vault):
    original = _condition("Synthetic depression alpha")
    conflicting = _condition("Synthetic pregnancy beta", onset="2025-01-01")
    for resource in (original, conflicting):
        fhir.ingest(vault, resource, None)
    return {**original, "onsetDateTime": conflicting["onsetDateTime"]}, conflicting


def _only_condition(vault, expected):
    rows = vault.execute("SELECT * FROM condition").fetchall()
    assert len(rows) == 1
    row = rows[0]
    docs = vault.execute("SELECT * FROM search_doc WHERE kind='condition'").fetchall()
    assert len(docs) == 1
    doc = docs[0]
    assert (doc["ref"], doc["category"], doc["ts"]) == (str(row["id"]), row["category"], row["onset"])
    raw = json.loads(row["raw_json"])
    assert raw["_caduceus"]["resource_ids"] == [expected["id"]]
    assert row["code"] == expected["code"]["coding"][0]["code"]
    assert row["onset"] == expected["onsetDateTime"]
    name = expected["code"]["text"]
    name_matches = row["name"] == name and raw["code"] == expected["code"]
    doc_matches = doc["title"].startswith(name + " [verification:") and doc["body"] == row["raw_json"]
    assert name_matches and doc_matches
    return row


def test_dated_copy_with_original_text_after_category_conflict(vault):
    original, _ = _conflicting_transition(vault)
    before = _only_condition(vault, original)
    changes = vault.total_changes
    counts = fhir.ingest(vault, original, None)
    after = _only_condition(vault, original)
    assert counts["condition"] == 0
    assert after["id"] == before["id"] and after["dedupe_key"] == before["dedupe_key"]
    assert after["category"] == "mental_health"
    assert vault.total_changes == changes


def test_plain_dated_copy_updates_in_place(vault):
    original = _condition("Synthetic finding alpha", onset="2025-01-01")
    fhir.ingest(vault, original, None)
    before = _only_condition(vault, original)
    copy = _condition("Synthetic finding alpha", onset="2025-01-01", clinical="resolved")
    counts = fhir.ingest(vault, copy, None)
    after = _only_condition(vault, copy)
    assert counts["condition"] == 0 and counts["condition_updated"] == 1
    assert after["id"] == before["id"] and after["clinical_status"] == "resolved"
    # A renamed copy keeps its own row, as before #39: the id match needs the stored text.
    renamed = _condition("Synthetic finding beta", onset="2025-01-01", clinical="resolved")
    assert fhir.ingest(vault, renamed, None)["condition"] == 1
    names = [row["name"] for row in vault.execute("SELECT name FROM condition ORDER BY id")]
    assert names == ["Synthetic finding alpha", "Synthetic finding beta"]


def test_exact_key_wins_over_the_id_match_on_an_old_duplicate(vault):
    # A vault from before the fix can hold two rows for one identity and onset (a plain rename).
    fhir.ingest(vault, _condition("Synthetic finding alpha", onset="2025-01-01"), None)
    fhir.ingest(vault, _condition("Synthetic finding beta", onset="2025-01-01"), None)
    changes = vault.total_changes
    counts = fhir.ingest(vault, _condition("Synthetic finding beta", onset="2025-01-01"), None)
    assert counts["condition"] == 0 and not counts.get("condition_updated") and vault.total_changes == changes
    fhir.ingest(vault, _condition("Synthetic finding beta", onset="2025-01-01", clinical="resolved"), None)
    rows = {row["name"]: row["clinical_status"] for row in vault.execute("SELECT name,clinical_status FROM condition")}
    assert rows == {"Synthetic finding alpha": "active", "Synthetic finding beta": "resolved"}


def test_a_rename_by_one_identity_leaves_a_shared_row_alone(vault):
    alpha = _condition("Synthetic finding alpha", onset="2025-01-01")
    fhir.ingest(vault, alpha, None)
    fhir.ingest(vault, {**alpha, "id": "c2"}, None)  # the same finding asserted by a second resource
    assert vault.execute("SELECT count(*) FROM condition").fetchone()[0] == 1
    fhir.ingest(vault, _condition("Synthetic depression beta", onset="2025-01-01"), None)
    rows = vault.execute("SELECT name FROM condition ORDER BY id").fetchall()
    assert [row["name"] for row in rows] == ["Synthetic finding alpha", "Synthetic depression beta"]
    retraction = _condition("Synthetic depression beta", onset="2025-01-01")
    retraction["verificationStatus"] = {"coding": [{"code": "entered-in-error"}]}
    fhir.ingest(vault, retraction, None)
    names = [row["name"] for row in vault.execute("SELECT name FROM condition")]
    assert names == ["Synthetic finding alpha"]


def test_dated_copy_with_different_onset_stays_separate(vault):
    for onset in ("2025-01-01", "2025-02-01"):
        counts = fhir.ingest(vault, _condition("Synthetic finding alpha", onset=onset), None)
        assert counts["condition"] == 1
    rows = vault.execute("SELECT onset FROM condition ORDER BY onset").fetchall()
    assert [row["onset"] for row in rows] == ["2025-01-01", "2025-02-01"]


def test_dated_copy_remains_retractable_by_identity(vault):
    original, conflicting = _conflicting_transition(vault)
    fhir.ingest(vault, original, None)
    _only_condition(vault, original)
    retraction = {**conflicting, "verificationStatus": {"coding": [{"code": "entered-in-error"}]}}
    counts = fhir.ingest(vault, retraction, None)
    assert counts["condition_retracted"] == 1
    assert vault.execute("SELECT count(*) FROM condition").fetchone()[0] == 0
    assert vault.execute("SELECT count(*) FROM search_doc WHERE kind='condition'").fetchone()[0] == 0
