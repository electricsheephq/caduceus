"""Harness check: one steps day through a Health Auto Export file."""
import json
from datetime import date

from .common import Home, Violation, close


def check(seed):
    with Home(today=date(2026, 3, 10)) as home:
        body = {"data": {"metrics": [{"name": "step_count", "units": "count", "data": [
            {"date": "2026-03-09 00:00:00 +0000", "qty": 1000 + seed, "source": "Phone"}]}]}}
        got = home.capture(op="import", path=str(home.write("hae.json", json.dumps(body))))
        answer = home.trend(op="series", metric="steps", bucket="day")
        points = answer.get("points") or []
        if len(points) != 1 or not close(points[0]["value"], 1000 + seed):
            return [Violation("smoke", seed, "SILENT_WRONG", "steps", json.dumps([got, answer])[:900])]
    return []
