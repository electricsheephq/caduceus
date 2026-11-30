"""0.4.4: replies carry no disclaimer line, and the medication-safety rule is unchanged."""
from pathlib import Path

from caduceus import hint, ops, session_plan
from caduceus.blueprints import BLUEPRINTS
from caduceus.knowledge import pack
from caduceus.tools import MEDICATION_RULE, TOOLS

ROOT = Path(__file__).resolve().parents[1]
GONE = ("not medical advice", "information with limits", "information, not medical", "limits line")
RULE = ("Never suggest starting, stopping or changing a medication or its dose; for any medication decision, "
        "say to talk to the prescriber.")


def _clean(text):
    low = text.lower()
    return not any(phrase in low for phrase in GONE)


def test_the_medication_rule_is_word_for_word_the_0_4_3_text():
    assert MEDICATION_RULE == RULE == ops.GUIDANCE


def test_the_vault_note_keeps_the_rule_and_asks_for_no_disclaimer():
    assert _clean(hint.HINT)
    assert ("Never suggest starting, stopping, switching or changing a medication, its form or its dose; "
            "for any medication decision, say to talk to the prescriber.") in hint.HINT
    assert "Add no disclaimer line to replies." in hint.HINT
    # The note id is unchanged, so notes already in old chats are still recognised.
    assert hint.NOTE_ID == "[Caduceus] This user keeps a private health vault on this machin"


def test_tool_descriptions_carry_the_rule_once_and_no_disclaimer():
    descriptions = {tool["name"]: tool["description"] for tool in TOOLS}
    for name in ("caduceus_genome", "caduceus_trend"):
        assert descriptions[name].count(RULE) == 1
    assert all(_clean(text) for text in descriptions.values())


def test_tool_result_fields_keep_the_accuracy_limits_only():
    assert _clean(pack.DISCLAIMER)
    assert "Do not start, stop, switch or dose a drug from this result; talk to your prescriber." in pack.DISCLAIMER
    assert "Chip data do not replace clinical pharmacogenetic testing." in pack.DISCLAIMER
    assert "rare variants can be missed or miscalled" in ops.CHIP_LIMITS
    source = (ROOT / "caduceus" / "session_plan.py").read_text(encoding="utf-8")
    assert '"limits": [ops.CHIP_LIMITS]' in source and session_plan


def test_scheduled_prompts_end_without_a_disclaimer():
    prompts = dict((key, spec["prompt_template"]) for key, spec in BLUEPRINTS)
    assert all(_clean(text) for text in prompts.values())
    assert RULE in prompts["research-watch"]
    for key in ("research-watch", "daily-check"):
        assert "Add no disclaimer line." in prompts[key]


def test_skills_ask_for_no_disclaimer_and_keep_the_prescriber_line():
    for name in ("caduceus-guide", "caduceus-research", "caduceus-session", "caduceus-setup"):
        assert _clean((ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")), name
    guide = (ROOT / "skills" / "caduceus-guide" / "SKILL.md").read_text(encoding="utf-8")
    assert 'End every answer about a medication with: "Talk to your prescriber before changing anything."' in guide
    assert "Add no disclaimer line to any answer." in guide


def test_the_printed_brief_keeps_its_0_4_3_note():
    assert pack.PRINTED_NOTE == (
        "Information with limits, not a diagnosis or a dosing recommendation. Chip data do not replace "
        "clinical pharmacogenetic testing. Do not start, stop, switch or dose a drug from this result; "
        "talk to your prescriber.")
    source = (ROOT / "caduceus" / "brief.py").read_text(encoding="utf-8")
    assert "from .knowledge.pack import PRINTED_NOTE as disclaimer" in source
