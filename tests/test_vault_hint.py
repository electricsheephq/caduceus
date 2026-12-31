"""The vault hint: a fixed note on a chat's first health turn, only when the vault holds data."""
import pytest

from conftest import FakeCtx, load_plugin_package
from caduceus import hint, tools
from caduceus.core import search
from caduceus.core.db import write_txn

OZEMPIC = "Why isn't my Ozempic working?"


@pytest.fixture(autouse=True)
def fresh_hint_state():
    hint._reset()
    yield
    hint._reset()


@pytest.fixture
def filled(vault):
    with write_txn(vault):
        search.index_doc(vault, kind="journal", ref="1", title="Note", body="felt fine", category="wellness")
    return vault


def add_medication(vault, drug, brand=None):
    with write_txn(vault):
        vault.execute("INSERT INTO medication_event(drug, brand, event, occurred_on, created_at) "
                      "VALUES (?, ?, 'start', '2026-01-01', '2026-01-01T00:00:00Z')", (drug, brand))


def ask(text, session="s1", history=None, ctx=None):
    return hint.pre_llm_call(ctx or FakeCtx(), session_id=session, user_message=text,
                             conversation_history=history or [], platform="cli", telemetry_schema_version=1)


def test_no_vault_or_empty_vault_gives_no_hint(data_dir):
    assert ask(OZEMPIC) is None
    assert not (data_dir / "vault.db").exists()  # the hook never creates the vault
    from caduceus.core.db import open_vault

    open_vault(data_dir / "vault.db").close()
    hint._reset()
    assert ask(OZEMPIC) is None


@pytest.mark.parametrize("setting, noted", [("mac", True), ("both", True), ("off", False), (None, False)])
def test_the_first_lab_report_meets_an_empty_vault_and_still_gets_the_note(data_dir, setting, noted):
    ctx = FakeCtx()
    if setting:
        ctx.config["lab_reports"] = setting
    note = ask("Please read this lab report for me: ~/report.pdf", ctx=ctx)
    assert bool(note) == noted and (not noted or "Never open a DNA, health or lab report file yourself" in note["context"])
    assert not noted or "The only exception is a picture that op=lab_report asks you to look at." in note["context"]
    assert ask("What is the weather like?", ctx=ctx) is None


@pytest.mark.parametrize("text", ["Read this lab report: ~/r.pdf", "Can you save this lab report? ~/a.pdf", "What does this lab report say?", "Two laboratory reports: ~/a.pdf ~/b.pdf"])
def test_a_lab_report_is_a_health_matter_without_me_or_my(data_dir, text):
    ctx = FakeCtx()
    ctx.config["lab_reports"] = "mac"
    assert ask(text, ctx=ctx)


def test_the_rule_stands_where_hermes_shows_it_before_the_tool_is_loaded():
    """Hermes lists a tool with the first sentence of its description, 80 characters at most. In a real chat, the agent opened
    the report itself in 4 of 4 tries while that sentence did not say it."""
    first = next(s for s in tools.TOOLS if s["name"] == "caduceus_capture")["description"].split(". ")[0] + "."
    assert len(first) <= 80 and "lab report" in first and "never open such files yourself" in first


def hinted_turn(text=OZEMPIC):
    """A user message as Hermes keeps it after the hook added the note."""
    return {"role": "user", "content": text, "api_content": text + "\n\n" + hint.HINT}


def test_first_health_turn_of_each_chat_gets_the_fixed_note(filled):
    assert ask(OZEMPIC, "s1") == {"context": hint.HINT}
    later = [hinted_turn(), {"role": "assistant", "content": "Your vault shows..."},
             {"role": "user", "content": "And would Mounjaro be different?"}]
    assert ask("And would Mounjaro be different?", "s1", later) is None
    assert ask(OZEMPIC, "s2") == {"context": hint.HINT}


def test_note_comes_back_when_it_drops_out_of_the_history(filled):
    assert ask(OZEMPIC, "s1") == {"context": hint.HINT}  # the chat's first health turn
    compacted = [{"role": "user", "content": "Summary of the earlier conversation: ..."},
                 {"role": "user", "content": "Should I stop my metformin?"}]  # the noted turn was compacted away
    assert ask("Should I stop my metformin?", "s1", compacted) == {"context": hint.HINT}


def test_note_in_history_counts_after_a_restart(filled):
    earlier = [hinted_turn(), {"role": "assistant", "content": "Your vault shows..."}]
    assert ask("What about my metformin?", "s1", earlier) is None
    hint._reset()
    quoted = [{"role": "assistant", "content": hint.HINT}]  # only user turns carry the note
    assert ask("What about my metformin?", "s2", quoted) == {"context": hint.HINT}
    hint._reset()
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    multimodal = [{"role": "user", "content": [image, {"type": "text", "text": OZEMPIC + "\n\n" + hint.HINT}]}]
    assert ask("What about my metformin?", None, multimodal) is None  # no session id: the history decides


def test_a_user_typing_the_tag_still_gets_the_note(filled):
    typed = "[Caduceus] Why isn't my Ozempic working?"
    current = [{"role": "user", "content": typed}]  # Hermes passes the current message in the history too
    assert ask(typed, "s1", current) == {"context": hint.HINT}


@pytest.mark.parametrize("text", [
    OZEMPIC,
    "Would Mounjaro be different for me than Ozempic?",
    "Should I stop taking metformin?",
    "How did I sleep last month?",
    "What does my APOE say?",
    "What's my genotype at rs6923761?",
    "Show my blood pressure since March",
    "Am I a carrier for anything?",
    "¿Por qué no me funciona Ozempic?",
    "Any side effects to watch for with tirzepatide?",
    "How many steps did I walk last week?",
    "How much weight have I lost since May?",
    "What did my labs say about my kidneys?",
    "Should I stop taking lisinopril?",
    "Is lisinopril causing side effects for me?",
    "What does my APOE4 mean?",
    "Am I APOE-e4?",
    "Am I a CYP2C19 poor metabolizer?",
    "Is my GLP-1 working?",
    "Should I take my pills at night?",
    "Are these pills safe together?",
    "How many steps did I take today?",
    "What do my variants mean?",
    "Is my lab work normal?",
    "How was my last lab?",
    "Should I take my tablets with food?",
    "My injections hurt, what should I do",
    "Am I healthy?",
    "Can I wean off this slowly?",
    "I have no metformin side effects; is it working?",
    "Should I take my tablet with food?",
    "No Ozempic side effects yet, is that normal?",
    "Are there any methods to avoid insulin side effects?",
    "Am I HLA-B27 positive?",
    "Are GLP-1s safe for me?",
    "Is my immune system healthy?",
    "I am on tablets for my thyroid",
    "How many steps per run did I take?",
])
def test_health_questions_get_the_note(filled, text):
    assert ask(text) == {"context": hint.HINT}


@pytest.mark.parametrize("text", [
    "hello",
    "Add a health check endpoint to the server",
    "Why does time.sleep block the event loop?",
    "Rename the enum variants",
    "Load the model weights from disk",
    "Explain dependency injection in FastAPI",
    "Write the weekly report",
    "Run the test steps again",
    "Mix 5 fun ideas for the launch",
    "Explain side effects in React",
    "What are my next steps for the release?",
    "Fix my health check endpoint",
    "Why does my time.sleep block?",
    "Show me the test steps",
    "Is my code healthy?",
    "Read me the tabloid headlines",
    "Fix the SQL injection in my code",
    "Start taking backups daily",
    "Run brew doctor and tell me what I should fix",
    "I want a heart icon on the like button",
    "Make the tags pill buttons for me",
    "Wire the RS232 port to my board",
    "Fix the caduceus tests for me",
    "Rename glp1_client.py to client.py",
    "How can I come off as less pushy?",
    "How many steps are needed to deploy?",
    "Should I start off with React?",
    "Make the filter pills rounder",
    "I started off by refactoring my parser",
    "Let me start off with the API",
    "Keep off my branch please, I'm rebasing",
    "I'm coming off a long release week",
    "How many steps per epoch should I use?",
    "Rename my enum variants",
    "Add dependency injection to my app",
    "Test my app on a tablet",
    "Here are my steps to reproduce",
    "I set weight decay in my optimizer",
    "Does my function have side effects?",
    "Is my cluster healthy?",
    "I set up my home lab",
    "Open the g6pdx file in my repo",
    "Fix my hla-ui component",
    "What are my next steps?",
    "My tablet will not charge",
    "Does my reducer cause side effects for me?",
])
def test_other_messages_get_nothing(filled, text):
    assert ask(text) is None


def test_recorded_medication_names_count_but_dose_form_words_do_not(filled):
    add_medication(filled, "Lisinopril 10 MG Oral Tablet")
    add_medication(filled, "levothyroxine", "Synthroid")
    assert ask("Is lisinopril fine with grapefruit?", "a") == {"context": hint.HINT}
    assert ask("Synthroid question", "b") == {"context": hint.HINT}
    assert ask("Order the oral history tablets weekly", "c") is None
    assert hint._name_words("metFORMIN 500 MG Oral Tablet [Glucophage]") == {"metformin", "glucophage"}
    assert hint._name_words("Semaglutide 0.25 MG/DOSE Pen Injector") == {"semaglutide"}
    assert hint._name_words("glucose blood VI test strips (Accu-Chek Guide) Strip") == {"glucose"}
    assert hint._name_words("Tylenol Extra Strength") == {"tylenol"}
    assert hint._name_words("Children's Tylenol") == {"tylenol"}
    assert hint._name_words("Test Strips [OneTouch Ultra]") == {"onetouch"}
    assert hint._name_words("insulin glargine 100 UNT/ML") == {"insulin"}
    assert hint._name_words("24 HR metformin hydrochloride 500 MG Extended Release Oral Tablet") == {"metformin"}
    assert hint._name_words("Daytime Cold & Flu Relief") == set()
    assert hint._name_words("Pen Needles [BD Ultra-Fine]") == set()
    assert hint._name_words("Blood Pressure Monitor") == set()


def test_recorded_supplies_do_not_turn_ordinary_words_into_triggers(filled):
    add_medication(filled, "glucose blood VI test strips (Accu-Chek Guide) Strip")
    add_medication(filled, "Tylenol Extra Strength")
    assert ask("Run the unit test again with extra logging", "a") is None
    assert ask("Did Tylenol help my headaches?", "b") == {"context": hint.HINT}


def test_the_note_is_constant_and_holds_no_vault_values(filled):
    add_medication(filled, "Lisinopril 10 MG Oral Tablet")
    assert ask("Is my lisinopril dose right?") == {"context": hint.HINT}
    assert "lisinopril" not in hint.HINT.lower()
    assert "prescriber" in hint.HINT and hint.HINT.startswith("[Caduceus] ")


def test_setting_off_means_no_note(filled):
    assert ask(OZEMPIC, ctx=FakeCtx({"vault_hint": False})) is None
    assert ask(OZEMPIC, ctx=FakeCtx({"vault_hint": True})) == {"context": hint.HINT}


def test_multimodal_turns_use_their_text_parts(filled):
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    assert ask([image]) is None
    assert ask([{"type": "text", "text": OZEMPIC}, image]) == {"context": hint.HINT}


def test_long_pastes_are_read_at_both_ends(filled):
    paste = "lorem ipsum " * 20_000
    assert ask(paste + " Should I stop my metformin?", "a") == {"context": hint.HINT}
    assert ask("Should I stop my metformin? " + paste, "b") == {"context": hint.HINT}


def test_errors_mean_no_note_and_never_a_block(filled, data_dir, monkeypatch):
    class BrokenConfig(FakeCtx):
        def get_config(self, key, default=None):
            raise RuntimeError("config unavailable")

    assert ask(OZEMPIC, "a", ctx=BrokenConfig()) == {"context": hint.HINT}  # unreadable setting: default on
    with monkeypatch.context() as patch:  # scoped: the data_dir fixture's setting must stay in place
        patch.setattr(hint, "_vault_state", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert ask(OZEMPIC, "b") is None
    hint._reset()
    filled.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # otherwise the write-ahead log still serves the data
    filled.close()
    for leftover in ("vault.db-wal", "vault.db-shm"):
        (data_dir / leftover).unlink(missing_ok=True)
    (data_dir / "vault.db").write_bytes(b"not a database" * 100)
    assert hint._vault_state() == (False, frozenset())  # unreadable: empty, and cached for the TTL
    assert ask(OZEMPIC, "c") is None


def test_vault_paths_with_uri_characters_still_work(tmp_path, monkeypatch):
    root = tmp_path / "health#backup?v=1 100%"
    root.mkdir()
    monkeypatch.setenv("CADUCEUS_DATA_DIR", str(root))
    from caduceus.core.db import open_vault

    conn = open_vault(root / "vault.db")
    with write_txn(conn):
        search.index_doc(conn, kind="journal", ref="1", title="Note", body="ok", category="wellness")
    conn.close()
    assert ask(OZEMPIC) == {"context": hint.HINT}


def test_a_vault_without_the_medication_table_still_counts(filled):
    with write_txn(filled):
        filled.execute("DROP TABLE medication_event")
    assert hint._vault_state() == (True, frozenset())
    assert ask(OZEMPIC) == {"context": hint.HINT}


def test_vault_state_is_cached_then_refreshed(vault, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(hint.time, "monotonic", lambda: clock[0])
    assert ask(OZEMPIC, "a") is None  # empty vault
    with write_txn(vault):
        search.index_doc(vault, kind="journal", ref="1", title="Note", body="ok", category="wellness")
    clock[0] += 10
    assert ask(OZEMPIC, "b") is None  # still the cached answer
    clock[0] += hint._TTL
    assert ask(OZEMPIC, "c") == {"context": hint.HINT}


def test_registered_hook_passes_hermes_kwargs_through(filled):
    ctx = FakeCtx()
    load_plugin_package().register(ctx)
    (callback,) = ctx.hooks["pre_llm_call"]
    out = callback(session_id="reg-1", task_id="t", turn_id="u", user_message=OZEMPIC, conversation_history=[],
                   is_first_turn=True, model="m", platform="cli", parent_session_id="", sender_id="",
                   telemetry_schema_version=1)
    assert out == {"context": hint.HINT}
    assert callback(session_id="reg-1", user_message=OZEMPIC, conversation_history=[hinted_turn()]) is None
