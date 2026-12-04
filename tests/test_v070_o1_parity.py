"""The standing O1 cases against an actual archived v0.5.1 checkout."""
from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

from oura_v070_o1_replay import OFFSETS, SEEDS, differences

ROOT = Path(__file__).resolve().parents[1]
REPLAY = Path(__file__).with_name("oura_v070_o1_replay.py")


def test_o1_ci_fetches_reference_tag():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    unit_checkout = workflow.split("  unit:", 1)[1].split("actions/setup-python", 1)[0]
    assert "fetch-depth: 0" in unit_checkout, "CI needs the v0.5.1 reference tag for O1"


def _archive(root, ref, name):
    tree = root / name
    tree.mkdir()
    archive = root / (name + ".tar")
    subprocess.run(["git", "archive", "--format=tar", "-o", str(archive), ref], cwd=ROOT, check=True)
    with tarfile.open(archive) as source:
        source.extractall(tree, filter="data")
    return tree


def _run(tree, root, seed, offsets, inclusive, *, prepare=False):
    env = dict(os.environ, CADUCEUS_DATA_DIR=str(root), HERMES_HOME=str(root / "unused-hermes"))
    output = subprocess.check_output(
        [sys.executable, "-IB", str(REPLAY), str(tree), str(seed), offsets, str(int(inclusive)), str(int(prepare))],
        env=env, timeout=120,
    )
    return json.loads(output)


@pytest.fixture(scope="module")
def o1_reference(tmp_path_factory):
    tag = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/tags/v0.5.1^{commit}"],
        cwd=ROOT, stdout=subprocess.DEVNULL,
    )
    if tag.returncode == 1:
        pytest.skip("v0.5.1 tag is not reachable in this checkout")
    tag.check_returncode()
    root = tmp_path_factory.mktemp("o1-reference")
    reference = _archive(root, "v0.5.1", "v051")
    legacy = _archive(root, "48fabf7", "v060")
    vaults = {}
    for name, tree in (("v051", reference), ("v060", legacy)):
        path = root / ("seed-" + name)
        assert _run(tree, path, 6102, "travel", False, prepare=True) is None
        vaults[name] = {file: (path / file).read_bytes() for file in ("samples.db", "vault.db")}
    return reference, vaults


@pytest.mark.parametrize(("seed", "offsets"), list(product(SEEDS, OFFSETS)))
def test_o1_parity(o1_reference, tmp_path, seed, offsets):
    reference, vaults = o1_reference
    # Cover both end-date conventions and all three starting vaults across the CI slice.
    inclusive = (SEEDS.index(seed) + tuple(OFFSETS).index(offsets)) % 2 == 0
    start = ("empty", "v051", "v060")[(SEEDS.index(seed) + tuple(OFFSETS).index(offsets)) % 3]

    def capture(tree, name):
        directory = tmp_path / name
        directory.mkdir()
        for file, payload in vaults.get(start, {}).items():
            (directory / file).write_bytes(payload)
        return _run(tree, directory, seed, offsets, inclusive)

    with ThreadPoolExecutor(max_workers=2) as executor:
        reference_run = executor.submit(capture, reference, "reference")
        candidate_run = executor.submit(capture, ROOT, "candidate")
        expected, actual = reference_run.result(), candidate_run.result()
    difference = differences(expected, actual)
    assert difference is None, (seed, offsets, inclusive, start, difference)
