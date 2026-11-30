"""Synthetic regressions for field boundaries and observation visibility."""

import json

import pytest

from caduceus import brief, ops
from caduceus.core import db, policy, search
from caduceus.core.policy import Category, Policy
from caduceus.genome import promethease
from caduceus.health import fhir
from caduceus.research import watch
from tests.test_v040_reports import _attachment, _bundle, _fetch, _import, _observation, _report


MARROW = "Bone marrow"
DEPRESSION = "Depression screening"
MENTAL = Policy(hidden=frozenset({Category.MENTAL_HEALTH}))
REPORT_MARKER = "migration:report_search_fields_v2"


def test_report_import_and_search_keep_field_boundaries(vault):
    fhir.ingest(vault, _report(code={"text": MARROW}, conclusion=DEPRESSION), None)
    assert vault.execute("SELECT category FROM clinical_report").fetchone()[0] == Category.MENTAL_HEALTH
    # Exercise the read-time check independently of the importer's single stored category.
    with db.write_txn(vault):
        vault.execute("UPDATE clinical_report SET category='records'")
        vault.execute("UPDATE search_doc SET category='records' WHERE kind='report'")
    assert _fetch(vault)["body"].splitlines() == [MARROW, DEPRESSION]
    assert _fetch(vault, policy=MENTAL)["withheld"] is True
    assert search.search(vault, "screening", policy=MENTAL, kinds=["report"])["withheld"] == 1
    assert search.browse(vault, policy=MENTAL, kinds=["report"])["withheld"] == 1


def test_report_narrative_keeps_attachment_boundaries(vault):
    fhir.ingest(vault, _report(presentedForm=[_attachment(MARROW), _attachment(DEPRESSION)]), None)
    assert vault.execute("SELECT category FROM clinical_report").fetchone()[0] == Category.MENTAL_HEALTH
    assert _fetch(vault)["narrative"].splitlines() == [MARROW, DEPRESSION]
    assert _fetch(vault, policy=MENTAL)["withheld"] is True


def test_report_search_keeps_title_body_boundary(vault):
    fhir.ingest(vault, _report(code={"text": MARROW}), None)
    with db.write_txn(vault):
        vault.execute("UPDATE search_doc SET body=? WHERE kind='report'", (DEPRESSION,))
    assert _fetch(vault, policy=MENTAL)["withheld"] is True


def test_fhir_concept_texts_keep_boundaries(vault):
    condition = {"resourceType": "Condition", "onsetDateTime": "2024-01-02",
                 "clinicalStatus": {"text": "active"},
                 "code": {"text": MARROW, "coding": [{"code": "synthetic", "display": DEPRESSION}]}}
    fhir.ingest(vault, condition, None)
    assert vault.execute("SELECT category FROM condition").fetchone()[0] == Category.MENTAL_HEALTH
    assert search.browse(vault, policy=MENTAL, kinds=["condition"])["withheld"] == 1


def test_medication_fields_and_phenotype_fields_are_checked_separately(vault, fake_ctx):
    fake_ctx.set_config("hidden_categories", [Category.MENTAL_HEALTH])
    med = ops.capture_tool(fake_ctx, {"op": "medication", "drug": MARROW, "brand": DEPRESSION,
                                      "date": "2024-01-02", "confirm": True})
    assert med.get("saved") is True and "drug" not in med
    # The omitted medication note starts with a topic that the end of its brand used to mask.
    ops.capture_tool(fake_ctx, {"op": "medication", "drug": "syntheticdrug", "brand": MARROW,
                               "text": DEPRESSION, "date": "2024-01-02", "confirm": True})
    assert ops.search_tool(fake_ctx, {"kinds": ["medication"]})["withheld"] == 2
    note = ops.capture_tool(fake_ctx, {"op": "phenotype", "trait": MARROW, "text": DEPRESSION,
                                       "stance": "confirms"})
    assert note.get("saved") is True and "text" not in note
    assert vault.execute("SELECT category FROM phenotype_note").fetchone()[0] == Category.MENTAL_HEALTH
    with db.write_txn(vault):
        vault.execute("UPDATE phenotype_note SET category='trait'")
        vault.execute("UPDATE search_doc SET category='trait', body='' WHERE kind='phenotype'")
    assert ops.search_tool(fake_ctx, {"kinds": ["phenotype"]})["withheld"] == 1


def test_legacy_medication_category_keeps_drug_and_brand_separate(vault, data_dir):
    with db.write_txn(vault):
        ref = vault.execute("INSERT INTO medication_event(drug,brand,event,occurred_on,created_at) "
                            "VALUES (?,?,'start','2024-01-02','2024-01-02')", (MARROW, DEPRESSION)).lastrowid
        search.index_doc(vault, kind="medication", ref=f"user:{ref}", title=MARROW, body="Synthetic entry",
                         category=Category.MEDICATION)
        vault.execute("ALTER TABLE medication_event DROP COLUMN category")
    reopened = db.open_vault(data_dir / "vault.db")
    try:
        assert reopened.execute("SELECT category FROM medication_event").fetchone()[0] == Category.MENTAL_HEALTH
        assert search.browse(reopened, policy=MENTAL, kinds=["medication"])["withheld"] == 1
    finally:
        reopened.close()


def test_research_title_and_summary_keep_field_boundaries(vault):
    item = {"source": "synthetic", "external_id": "study", "title": MARROW, "summary": DEPRESSION,
            **dict.fromkeys(("journal", "year", "pub_date", "doi", "pmid", "pmcid", "url"))}
    item = watch._match(item, {}, {}, {})
    assert item["category"] == Category.MENTAL_HEALTH
    with db.write_txn(vault):
        watch_id = vault.execute("INSERT INTO watch(name,terms_json,sources_json,created_at) "
                                 "VALUES ('synthetic','{}','[]','2024-01-02')").lastrowid
        watch._store(vault, item, watch_id, "2024-01-02")
        watch._store(vault, item, watch_id, "2024-01-03")
    assert search.browse(vault, policy=MENTAL, kinds=["research"])["withheld"] == 1


def test_promethease_nested_fields_and_genotype_info_keep_boundaries():
    decoded = promethease.DecodedReport(
        records=[{"rsnum": "rs900001", "title": MARROW, "summary": DEPRESSION},
                 {"rsnum": "rs900002", "title": MARROW},
                 {"rsnum": "rs900003", "title": "Synthetic", "med": [MARROW, DEPRESSION]}],
        genotype_info={"rsinfo:rs900002": {"set": "rsinfo", "genotypes": [DEPRESSION]}})
    assert [row[9] for row in promethease._snapshot_rows(decoded)] == [
        Category.MENTAL_HEALTH, Category.GENERAL, Category.MENTAL_HEALTH, Category.MENTAL_HEALTH]


def test_report_reindex_rebuilds_old_body_once(vault, data_dir):
    fhir.ingest(vault, _bundle(
        _report(code={"text": MARROW}, conclusion=DEPRESSION, text={"div": "<p>Synthetic archive</p>"}),
        _report(rid="protected", code={"text": MARROW}, conclusion=DEPRESSION),
    ), None)
    first, protected = [row[0] for row in vault.execute("SELECT id FROM clinical_report ORDER BY id")]
    with db.write_txn(vault):
        vault.execute("DELETE FROM settings WHERE key=?", (REPORT_MARKER,))
        vault.execute("UPDATE clinical_report SET category='records' WHERE id=?", (first,))
        vault.execute("UPDATE clinical_report SET category='reproductive' WHERE id=?", (protected,))
        vault.execute("UPDATE search_doc SET body=?,category='records' WHERE kind='report' AND ref=?",
                      (f"{MARROW} {DEPRESSION} Synthetic archive", str(first)))
        vault.execute("UPDATE search_doc SET category='reproductive' WHERE kind='report' AND ref=?",
                      (str(protected),))
        # Record only write counts, including UPDATEs whose resulting values are unchanged.
        vault.execute("CREATE TABLE report_reindex_writes (n INTEGER NOT NULL)")
        vault.execute("CREATE TRIGGER count_report_reindex AFTER UPDATE ON search_doc WHEN NEW.kind='report' "
                      "BEGIN INSERT INTO report_reindex_writes VALUES (1); END")
    for _ in range(2):
        reopened = db.open_vault(data_dir / "vault.db")
        try:
            assert _fetch(reopened)["body"].splitlines() == [MARROW, DEPRESSION, "Synthetic archive"]
            assert _fetch(reopened, policy=MENTAL)["withheld"] is True
            assert search.search(reopened, "archive", policy=Policy(), kinds=["report"])["results"]
            assert search.search(reopened, "archive", policy=MENTAL, kinds=["report"])["withheld"] == 1
            assert _fetch(reopened, "protected")["category"] == Category.REPRODUCTIVE
            assert reopened.execute("SELECT count(*) FROM report_reindex_writes").fetchone()[0] == 2
            assert reopened.execute("SELECT 1 FROM settings WHERE key=?", (REPORT_MARKER,)).fetchone()
        finally:
            reopened.close()


@pytest.mark.parametrize("topic", [Category.REPRODUCTIVE, Category.MENTAL_HEALTH])
@pytest.mark.parametrize("field", ["name", "value", "note"])
def test_observation_word_checks_on_every_read_path(vault, fake_ctx, tmp_path, topic, field):
    words = "Anxiety screen in pregnancy"
    obs = _observation("measure", "1234-5", 10)
    if field == "name":
        obs["code"]["text"] = words
    elif field == "value":
        obs.pop("valueQuantity")
        obs["valueString"] = words
    else:
        obs["note"] = [{"text": words}]
    report = _report(result=[{"reference": "urn:uuid:measure"}])
    assert _import(vault, tmp_path, _bundle(report, obs)).status == "succeeded"
    if field == "name":
        # An actual first-topic category already withholds the whole linked report for mental health.
        assert vault.execute("SELECT category FROM observation").fetchone()[0] == Category.MENTAL_HEALTH
        assert _fetch(vault, policy=MENTAL)["withheld"] is True
        # Exercise the separate linked word check with a legacy row filed under its base category.
        if topic == Category.MENTAL_HEALTH:
            with db.write_txn(vault):
                vault.execute("UPDATE observation SET category='records'")
                vault.execute("UPDATE search_doc SET category='records' WHERE kind='observation'")
    ref = search.browse(vault, policy=Policy(), kinds=["observation"])["results"][0]["ref"]
    for hidden in ([], [topic]):
        fake_ctx.set_config("hidden_categories", hidden)
        policy = ops.policy_for(fake_ctx)
        withheld = int(bool(hidden))
        for args in ({"query": "measurement" if field != "name" else "screen", "kinds": ["observation"]},
                     {"kinds": ["observation"]}):
            result = ops.search_tool(fake_ctx, args)
            assert result.get("withheld", 0) == withheld and len(result["results"]) == 1 - withheld
        fetched = ops.search_tool(fake_ctx, {"ref": ref})
        assert bool(fetched.get("withheld")) == bool(hidden)
        linked = _fetch(vault, policy=policy)
        assert linked["withheld"] == withheld and len(linked["results"]) == 1 - withheld
        labs = ops.trend_tool(fake_ctx, {"op": "labs", "lab": "1234-5"})
        assert labs.get("withheld", 0) == withheld and len(labs["points"]) == 1 - withheld
        discovery = ops.trend_tool(fake_ctx, {"op": "metrics"})
        assert discovery.get("withheld", 0) == withheld and len(discovery["clinical_series"]) == 1 - withheld
        plan = ops.capture_tool(fake_ctx, {"op": "session_plan"})
        own = next(area for area in plan["areas"] if area["key"] == "own_numbers")
        assert plan.get("withheld", 0) == withheld and len(own["items"]) == 1 - withheld


def test_open_policy_adds_no_observation_query_or_word_scan(vault, monkeypatch):
    fhir.ingest(vault, _observation("measure", "1234-5", 10), None)

    def unexpected_scan(*args, **kwargs):
        pytest.fail("an open policy should skip the word scan")

    monkeypatch.setattr(policy, "sensitive_categories", unexpected_scan)
    found = search.browse(vault, policy=Policy(), kinds=["observation"])
    ref = found["results"][0]["ref"]
    observation_reads = []
    vault.set_trace_callback(lambda sql: observation_reads.append(True) if "FROM observation " in sql else None)
    try:
        assert search.search(vault, "measurement", policy=Policy())["results"]
        assert search.browse(vault, policy=Policy(), kinds=["observation"])["results"]
        assert search.fetch(vault, ref, policy=Policy())["kind"] == "observation"
        assert not observation_reads
    finally:
        vault.set_trace_callback(None)


REPRODUCTIVE = Policy(hidden=frozenset({Category.REPRODUCTIVE}))


@pytest.mark.parametrize("field,path", [
    ("panel", "browse"), ("panel", "search"), ("panel", "series"),
    ("coding", "browse"), ("value_coding", "series"),
    ("interpretation", "search"), ("interpretation", "fetch"), ("interpretation", "series"),
    ("interpretation", "linked"), ("interpretation", "discovery"),
    ("interpretation", "brief"), ("interpretation", "plan"), ("narrative", "search"),
])
def test_observation_checks_other_stored_text(vault, fake_ctx, field, path):
    topic = MENTAL if field == "narrative" else REPRODUCTIVE
    obs = _observation("measure", "1234-5", 10)
    words = "Anxiety screen in pregnancy"
    if field == "panel":
        obs["code"]["text"] = words
        obs["component"] = [{"code": {"text": "Item score", "coding": [{"code": "1234-5"}]},
                             "valueQuantity": obs.pop("valueQuantity")}]
    elif field == "coding":
        obs["code"]["text"] = "Screening score"
        obs["code"]["coding"][0]["display"] = words
    elif field == "value_coding":
        del obs["valueQuantity"]
        obs["valueCodeableConcept"] = {"text": "Normal", "coding": [{"code": "custom", "display": words}]}
    elif field == "interpretation":
        obs["code"]["text"] = "Serum hCG"
        obs["interpretation"] = [{"text": "Consistent with early pregnancy"}]
    else:
        obs["code"]["text"] = "Score"
        obs["text"] = {"div": "<div>Depression screen total</div>"}
    fhir.ingest(vault, _bundle(obs, _report(result=[{"reference": "urn:uuid:measure"}])), None)
    if path == "browse":
        reply = search.browse(vault, policy=topic, kinds="observation")
        assert reply["withheld"] == 1 and not reply["results"]
    elif path == "search":
        reply = search.search(vault, "depression" if topic == MENTAL else "pregnancy", policy=topic, kinds="observation")
        assert reply["withheld"] == 1 and not reply["results"]
    elif path == "fetch":
        assert search.fetch(vault, "observation:1", policy=topic)["withheld"] is True
    elif path == "series":
        reply = fhir.observation_series(vault, "1234-5", policy=topic)
        assert reply["withheld"] == 1 and not reply["points"] and not reply["unplotted_points"]
    elif path == "linked":
        report = _fetch(vault, policy=topic)
        assert report["withheld"] == 1 and not report["results"]
    elif path == "discovery":
        reply = fhir.clinical_series(vault, policy=topic)
        assert reply["withheld"] == 1 and not reply["clinical_series"]
    elif path == "brief":
        html, withheld = brief._labs_section(vault, topic, ["1234-5"])
        assert withheld == 1 and not html
    else:
        fake_ctx.set_config("hidden_categories", list(topic.hidden))
        reply = ops.capture_tool(fake_ctx, {"op": "session_plan"})
        own = next(area for area in reply["areas"] if area["key"] == "own_numbers")
        assert reply["withheld"] == 1 and not own["items"]


@pytest.mark.parametrize("panel", [False, True], ids=["observation", "component"])
def test_range_labels_are_omitted_without_hiding_numeric_bounds(vault, fake_ctx, panel):
    obs = _observation("tsh", "3016-3", 2)
    obs["code"]["text"] = "TSH"
    obs["referenceRange"] = [{"low": {"value": 1}, "high": {"value": 4},
                              "text": "Pregnancy, 1st trimester", "type": {"text": "Trimester type"},
                              "appliesTo": [{"text": "Trimester group"}]}]
    if panel:
        obs["component"] = [{key: obs.pop(key) for key in ("code", "valueQuantity", "referenceRange")}]
        obs["code"] = {"text": "Synthetic panel"}
    fhir.ingest(vault, obs, None)
    raw = vault.execute("SELECT raw_json FROM observation").fetchone()[0]
    assert "Trimester group" in raw
    fetched = search.fetch(vault, "observation:1", policy=REPRODUCTIVE)
    part = json.loads(fetched["body"])
    if panel:
        part = part["component"][0]
    bounds = {"low": {"value": 1}, "high": {"value": 4}}
    assert part["referenceRange"] == [bounds]
    series = fhir.observation_series(vault, "3016-3", policy=REPRODUCTIVE)
    assert series["withheld"] == 0 and series["points"][0]["reference_ranges"] == [bounds]
    html, withheld = brief._labs_section(vault, REPRODUCTIVE, ["3016-3"])
    assert withheld == 0 and "1 to 4" in html and "trimester" not in html.lower()
    fake_ctx.set_config("hidden_categories", [Category.REPRODUCTIVE])
    plan = ops.capture_tool(fake_ctx, {"op": "session_plan"})
    own = next(area for area in plan["areas"] if area["key"] == "own_numbers")
    assert plan.get("withheld", 0) == 0 and own["items"][0]["reference_range"] == {"low": 1, "high": 4}
    assert "trimester" not in json.dumps(plan).lower()
    assert vault.execute("SELECT raw_json FROM observation").fetchone()[0] == raw


def test_old_range_labels_are_not_matched_or_snippeted(vault, data_dir):
    fhir.ingest(vault, _observation("tsh", "3016-3", 2, referenceRange=[{"text": "Synthetic pregnancy"}]), None)
    raw = vault.execute("SELECT raw_json FROM observation").fetchone()[0]
    with db.write_txn(vault):
        vault.execute("UPDATE search_doc SET body=? WHERE kind='observation'", (raw,))
        vault.execute("DELETE FROM settings WHERE key='migration:observation_search_ranges_v1'")
    reopened = db.open_vault(data_dir / "vault.db")
    try:
        reply = search.search(reopened, "pregnancy", policy=REPRODUCTIVE, kinds="observation")
        assert reply["withheld"] == 0 and not reply["results"]
        for found in (search.search(reopened, "measurement", policy=REPRODUCTIVE, kinds="observation"),
                      search.browse(reopened, policy=REPRODUCTIVE, kinds="observation")):
            assert len(found["results"]) == 1 and "pregnancy" not in found["results"][0]["snippet"]
        assert reopened.execute("SELECT raw_json FROM observation").fetchone()[0] == raw
    finally:
        reopened.close()


@pytest.mark.parametrize("kind", ["condition", "research"])
@pytest.mark.parametrize("path", ["search", "browse", "fetch"])
def test_condition_and_research_index_check_second_topic(vault, kind, path):
    words = "Anxiety in pregnancy"
    if kind == "condition":
        fhir.ingest(vault, {"resourceType": "Condition", "onsetDateTime": "2024-01-02",
                            "code": {"text": words}}, None)
    else:
        item = {"source": "synthetic", "external_id": "study", "title": "Anxiety study", "summary": words,
                **dict.fromkeys(("journal", "year", "pub_date", "doi", "pmid", "pmcid", "url"))}
        with db.write_txn(vault):
            watch_id = vault.execute("INSERT INTO watch(name,terms_json,sources_json,created_at) "
                                     "VALUES ('synthetic','{}','[]','2024-01-02')").lastrowid
            watch._store(vault, watch._match(item, {}, {}, {}), watch_id, "2024-01-02")
    assert vault.execute("SELECT category FROM search_doc WHERE kind=?", (kind,)).fetchone()[0] == Category.MENTAL_HEALTH
    if path == "fetch":
        assert search.fetch(vault, f"{kind}:1", policy=REPRODUCTIVE)["withheld"] is True
    else:
        reply = (search.search(vault, "pregnancy", policy=REPRODUCTIVE, kinds=kind) if path == "search"
                 else search.browse(vault, policy=REPRODUCTIVE, kinds=kind))
        assert reply["withheld"] == 1 and not reply["results"]


@pytest.mark.parametrize("field", ["summary", "why"])
def test_research_digest_checks_all_returned_text(field):
    item = {"title": "Anxiety study", "category": Category.MENTAL_HEALTH}
    item[field] = "Pregnancy" if field == "summary" else {"drugs": ["Pregnancy"]}
    assert ops._filter_watch({"new_items": [item]}, Policy())["new_items"] == [item]
    result = ops._filter_watch({"new_items": [item]}, REPRODUCTIVE)
    assert result["withheld"] == 1 and not result["new_items"]


def test_report_plain_attachment_keeps_internal_line_breaks(vault):
    attachment = _attachment("Specimen:  bone marrow\nDepression screening positive")
    fhir.ingest(vault, _report(presentedForm=[attachment]), None)
    assert vault.execute("SELECT category FROM clinical_report").fetchone()[0] == Category.MENTAL_HEALTH
    assert _fetch(vault)["narrative"].splitlines() == ["Specimen: bone marrow", "Depression screening positive"]


def test_report_v2_rebuilds_legacy_narratives_and_keeps_stripped_attachments(vault, data_dir):
    section = {"title": MARROW, "text": {"div": "<div>Depression screening positive</div>"}}
    fhir.ingest(vault, _bundle(_report("Composition", "composition", section=[section]),
                               _report("DiagnosticReport", "diagnostic", text={"div": f"<p>{MARROW}</p>"},
                                       conclusionCode=[{"coding": [{"display": DEPRESSION}]}]),
                               _report("DiagnosticReport", "attached", presentedForm=[_attachment("Unique inline text")])), None)
    flattened = f"{MARROW} Depression screening positive"
    with db.write_txn(vault):
        for ident in (1, 2):
            vault.execute("UPDATE clinical_report SET narrative=?,category='records' WHERE id=?", (flattened, ident))
            vault.execute("UPDATE search_doc SET body=?,category='records' WHERE kind='report' AND ref=?",
                          (flattened, str(ident)))
        vault.execute("INSERT OR IGNORE INTO settings(key,value_json,updated_at) VALUES (?, 'true', '2024-01-02')",
                      ("migration:report_search_fields_v1",))
        vault.execute("DELETE FROM settings WHERE key='migration:report_search_fields_v2'")
    reopened = db.open_vault(data_dir / "vault.db")
    try:
        assert [_fetch(reopened, rid, policy=MENTAL)["withheld"] is True
                for rid in ("composition", "diagnostic")] == [True, True]
        assert _fetch(reopened, "composition")["narrative"].splitlines() == [MARROW, "Depression screening positive"]
        assert _fetch(reopened, "diagnostic")["narrative"].splitlines() == [MARROW, DEPRESSION]
        assert _fetch(reopened, "attached")["narrative"] == "Unique inline text"
    finally:
        reopened.close()


@pytest.mark.parametrize(("kind", "field"), [
    ("DiagnosticReport", "conclusion"),
    ("DocumentReference", "description"),
])
def test_report_v2_rebuilds_legacy_conclusion(vault, data_dir, kind, field):
    conclusion = "Specimen: bone marrow\nDepression screening positive"
    fhir.ingest(vault, _report(kind, **{field: conclusion}), None)
    flattened = conclusion.replace("\n", " ")
    with db.write_txn(vault):
        vault.execute("UPDATE clinical_report SET conclusion=?,category='records'", (flattened,))
        vault.execute("UPDATE search_doc SET body=title || ' ' || ?,category='records' WHERE kind='report'", (flattened,))
        vault.execute("DELETE FROM settings WHERE key=?", (REPORT_MARKER,))
    reopened = db.open_vault(data_dir / "vault.db")
    try:
        row = reopened.execute("SELECT category,conclusion FROM clinical_report").fetchone()
        assert tuple(row) == (Category.MENTAL_HEALTH, conclusion)
        assert _fetch(reopened)["body"].splitlines()[1:] == conclusion.splitlines()
        assert _fetch(reopened, policy=MENTAL)["withheld"] is True
    finally:
        reopened.close()


def test_report_reindex_skips_and_counts_invalid_json(vault, data_dir):
    fhir.ingest(vault, _bundle(_report(rid="broken"), _report(rid="valid", conclusion=DEPRESSION)), None)
    with db.write_txn(vault):
        vault.execute("UPDATE clinical_report SET raw_json='{' WHERE id=1")
        vault.execute("UPDATE search_doc SET body='' WHERE kind='report' AND ref='2'")
        vault.execute("DELETE FROM settings WHERE key IN ('migration:report_search_fields_v1', 'migration:report_search_fields_v2')")
    for _ in range(2):
        reopened = db.open_vault(data_dir / "vault.db")
        try:
            marker = reopened.execute("SELECT value_json FROM settings WHERE key='migration:report_search_fields_v2'")
            assert json.loads(marker.fetchone()[0])["skipped_invalid_json"] == 1
            assert reopened.execute("SELECT raw_json FROM clinical_report WHERE id=1").fetchone()[0] == "{"
            assert search.search(reopened, "depression", policy=MENTAL, kinds="report")["withheld"] == 1
        finally:
            reopened.close()


def test_orphaned_observation_checks_indexed_title_and_body(vault):
    with db.write_txn(vault):
        for ref, title, body in (("title", DEPRESSION, "Synthetic"),
                                 ("json", "Synthetic", json.dumps({"first": MARROW, "second": DEPRESSION})),
                                 ("plain", "Synthetic", DEPRESSION)):
            search.index_doc(vault, kind="observation", ref=ref, title=title, body=body, category=Category.RECORDS)
    result = search.browse(vault, policy=MENTAL, kinds="observation")
    assert result["withheld"] == 3 and not result["results"]


@pytest.mark.parametrize("path", ["browse", "metrics"])
def test_observation_checks_identical_strings_once(vault, monkeypatch, path):
    label = "Repeated synthetic label"
    observation = _observation("measure", "1234-5", 10, note=[{"text": label}])
    observation["code"]["text"] = label
    observation["code"]["coding"][0]["display"] = label
    fhir.ingest(vault, observation, None)
    scans = []
    original = policy.sensitive_categories

    def record_scan(value, **kwargs):
        if value == label:
            scans.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(policy, "sensitive_categories", record_scan)
    if path == "browse":
        result = search.browse(vault, policy=MENTAL, kinds="observation")
        assert result["results"]
    else:
        result = fhir.clinical_series(vault, policy=MENTAL)
        assert result["clinical_series"]
    assert result["withheld"] == 0
    assert len(scans) == 1


@pytest.mark.parametrize("field", ["indexed_body", "stored_name", "stored_note"])
def test_observation_checks_divergent_index_and_stored_fields(vault, field):
    fhir.ingest(vault, _observation("measure", "1234-5", 10), None)
    with db.write_txn(vault):
        if field == "stored_name":
            vault.execute("UPDATE observation SET name=?", (DEPRESSION,))
        elif field == "stored_note":
            vault.execute("UPDATE observation SET raw_json=json_set(raw_json,'$.note',json(?))",
                          (json.dumps([{"text": DEPRESSION}]),))
        else:
            vault.execute("UPDATE search_doc SET body=json_set(body,'$.index_only',?) WHERE kind='observation'",
                          (DEPRESSION,))
    assert search.search(vault, "synthetic", policy=MENTAL, kinds="observation")["withheld"] == 1
    assert search.browse(vault, policy=MENTAL, kinds="observation")["withheld"] == 1
    assert search.fetch(vault, "observation:1", policy=MENTAL)["withheld"] is True
