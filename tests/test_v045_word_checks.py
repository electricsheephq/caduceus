"""Synthetic regressions for field boundaries and observation visibility."""

import pytest

from caduceus import ops
from caduceus.core import db, policy, search
from caduceus.core.policy import Category, Policy
from caduceus.genome import promethease
from caduceus.health import fhir
from caduceus.research import watch
from tests.test_v040_reports import _attachment, _bundle, _fetch, _import, _observation, _report


MARROW = "Bone marrow"
DEPRESSION = "Depression screening"
MENTAL = Policy(hidden=frozenset({Category.MENTAL_HEALTH}))
REPORT_MARKER = "migration:report_search_fields_v1"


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
