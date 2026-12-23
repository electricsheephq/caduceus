"""Run a number-truth surface over many seeds.

    python tests/truth/run.py SURFACE --start 0 --count 1000 --workers 2 --out found.jsonl

A surface is ``tests/truth/<SURFACE>.py`` with ``check(seed) -> list[Violation]``. Same seed, same person, always.
Exit 1 when anything that can happen in real use (common or plausible) was found, unless ``known.txt`` lists its rule.

``--alter 7.7`` tests the checker itself: it adds 7.7 to one number of each person's answers, and exit 1 then means that
some change went unnoticed, because a known limit or a note was taken to explain any number. It changes daily values and
lab results only, and can't show that a limit wrongly explains one particular old or mixed number."""
from __future__ import annotations

import argparse
import importlib
import logging
import random
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tests.truth.common import Home, Violation  # noqa: E402


def one(job):
    surface, seed = job
    logging.disable(logging.CRITICAL)
    module = importlib.import_module("tests.truth." + surface)
    try:
        return seed, module.check(seed)
    except Exception:
        return seed, [Violation(surface, seed, "CRASH", "checker-or-tool-raised", traceback.format_exc()[-1500:])]


def altered(job):
    """(seed, what was changed or None, whether the checker noticed)."""
    surface, seed, add = job
    real, rng, left, changed = Home.trend, random.Random(seed), [seed % 4], []

    def trend(home, **args):
        answer = real(home, **args)
        points = [p for p in answer.get("points") or () if type(p.get("value")) in (int, float)]
        if args.get("op") in ("series", "labs") and args.get("bucket") in (None, "day") and points and not changed:
            if left[0]:
                left[0] -= 1
            else:
                point = rng.choice(points)
                changed.append(f"{args.get('metric') or args.get('lab')} {point.get('day') or point.get('date')}")
                point["value"] += add
        return answer

    Home.trend = trend
    try:
        found = one((surface, seed))[1]
    finally:
        Home.trend = real
    known = known_rules(surface)
    return seed, changed, any(v.realism != "ghost" and v.rule not in known for v in found)


def alter(args):
    jobs = ((args.surface, seed, args.alter) for seed in range(args.start, args.start + args.count))
    with ProcessPoolExecutor(args.workers) as pool:
        results = [row for row in pool.map(altered, jobs, chunksize=8) if row[1]]
    missed = [f"{seed} ({changed[0]})" for seed, changed, noticed in results if not noticed]
    print(f"{args.surface}: one number changed for {len(results)} people, {len(results) - len(missed)} noticed")
    if missed:
        print(f"not noticed: {', '.join(missed[:20])}")
    return int(bool(missed) or not results)


def known_rules(surface):
    """Rules of *surface* that known.txt accepts. Every line is "surface rule  reason"."""
    lines = (Path(__file__).parent / "known.txt").read_text(encoding="utf-8").splitlines()
    rows = [line.split(None, 2) for line in lines if line.strip() and not line.startswith("#")]
    if short := [row for row in rows if len(row) < 3]:
        raise SystemExit(f"known.txt: give a reason for {short}")
    return {rule for name, rule, _ in rows if name == surface}


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("surface")
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--out")
    parser.add_argument("--alter", type=float)
    args = parser.parse_args(argv)
    if args.count < 1:
        parser.error("--count: at least one person")
    if args.alter:
        return alter(args)
    began, found, tally = time.monotonic(), 0, Counter()
    out = open(args.out, "w", encoding="utf-8") if args.out else None
    jobs = ((args.surface, seed) for seed in range(args.start, args.start + args.count))
    with ProcessPoolExecutor(args.workers) as pool:
        for _seed, violations in pool.map(one, jobs, chunksize=8):
            found += bool(violations)
            for item in violations:
                tally[item.kind, item.rule, item.realism] += 1
                if out:
                    out.write(item.line() + "\n")
    if out:
        out.close()
    print(f"{args.surface}: {args.count} people from seed {args.start}, {found} with a violation, "
          f"{time.monotonic() - began:.0f} s")
    known = known_rules(args.surface)
    for (kind, rule, realism), n in tally.most_common():
        print(f"  {n:6d}  {kind:14s} {'known' if rule in known else realism:9s} {rule}")
    new = sorted({rule for kind, rule, realism in tally if kind == "CRASH" or realism != "ghost" and rule not in known})
    if new:
        print(f"{args.surface}: wrong numbers that are not a known limit: {', '.join(new)}")
    return int(bool(new))


if __name__ == "__main__":
    raise SystemExit(main())
