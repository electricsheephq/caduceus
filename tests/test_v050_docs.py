import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import load_plugin_package

ROOT = Path(__file__).resolve().parents[1]


def test_conduit_disclosure_and_setup_match_the_manifest(fake_ctx):
    disclosure = ("The Conduit sync reads health data the Conduit app already stored in this Hermes profile, "
                  "through Conduit's own tool, and sends nothing out.")
    for path in ("plugin.yaml", "README.md", "SECURITY.md"):
        assert disclosure in (ROOT / path).read_text()
    readme = (ROOT / "README.md").read_text().split("### Conduit\n", 1)[1].split("\n## ", 1)[0]
    assert "own privacy\nsettings govern who can read the data" in readme
    assert "Conduit's subagent restriction applies to the sync call itself." in readme
    assert "conduit_push" in readme and "source=conduit" in readme
    for skill in ("caduceus-setup", "caduceus-guide"):
        assert "source=conduit" in (ROOT / "skills" / skill / "SKILL.md").read_text()
    assert "## 0.5.0" in (ROOT / "CHANGELOG.md").read_text().splitlines()
    load_plugin_package().register(fake_ctx)
    schema = fake_ctx.tools["caduceus_capture"]["schema"]["parameters"]["properties"]
    assert schema["source"]["enum"] == ["hae", "conduit", "eva01", "phone", "oura", "all"]
    blueprint = fake_ctx.blueprints["hae-sync"]
    assert blueprint["title"] == "Health sync"
    assert all(term in blueprint["prompt_template"] for term in ("[SILENT]", "previous_sync", "sources map"))


def test_oura_disclosure_matches_manifest_and_security():
    disclosure = ("Oura sync is off until you run `/caduceus oura connect`. It sends your access token and date ranges "
                  "to Oura's API (api.ouraring.com) and stores the replies in your vault on this machine. "
                  "It sends your Oura app's client secret only to Oura's token endpoint (on ouraring.com); "
                  "the client ID, which is public, is also part of the consent link.")
    for path in ("plugin.yaml", "README.md", "SECURITY.md"):
        assert disclosure in " ".join((ROOT / path).read_text().split())


def test_keychain_guard_blocks_all_subprocess_entry_points():
    assert not any(name.startswith("OURA_") for name in os.environ)
    for call in (subprocess.run, subprocess.check_output, subprocess.Popen):
        with pytest.raises(AssertionError, match="^tests must never read the Keychain$"):
            call(["/usr/bin/security"])
    assert subprocess.check_output([sys.executable, "-c", "print('allowed')"]).strip() == b"allowed"
