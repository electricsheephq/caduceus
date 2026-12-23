"""Shared harness for the number-truth checks. It drives the public tools only; surfaces work out the truth themselves."""
from __future__ import annotations

import datetime as _dt
import importlib
import json
import re
import os
import pkgutil
import shutil
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _path in (str(ROOT), str(ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
import caduceus  # noqa: E402,F401

KINDS = ("SILENT_WRONG", "SILENT_MISSING", "SYNC_ONLY", "MISLABELLED", "UNSTABLE", "CRASH")


@dataclass
class Violation:
    """One wrong answer. ``faults`` names what was done to the data; ``realism`` is common, plausible or ghost."""
    surface: str
    seed: int
    kind: str
    rule: str
    detail: str
    faults: list = field(default_factory=list)
    realism: str = "plausible"

    def __post_init__(self):
        assert self.kind in KINDS and self.realism in ("common", "plausible", "ghost")

    def line(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True)


class Home:
    """A throwaway Caduceus: its own data folder, a fake Hermes context and the four public tools."""

    def __init__(self, *, config=None, today: _dt.date | None = None):
        from conftest import FakeCtx

        self.ctx, self.today = FakeCtx(config), today
        self._undo = []

    def __enter__(self):
        self.root = Path(tempfile.mkdtemp(prefix="caduceus-truth-"))
        self.data = self.root / "data"
        self.data.mkdir()
        self._env = {key: os.environ.get(key) for key in ("CADUCEUS_DATA_DIR", "HERMES_HOME")}
        os.environ["CADUCEUS_DATA_DIR"], os.environ["HERMES_HOME"] = str(self.data), str(self.root / "home")
        if self.today is not None:
            self.freeze(self.today)
        return self

    def __exit__(self, *_exc):
        from caduceus.core import jobs

        jobs.join("oura-ext", timeout=30)
        self._thaw()
        for key, value in self._env.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        shutil.rmtree(self.root, ignore_errors=True)

    def freeze(self, today: _dt.date):
        """Make Caduceus believe it is noon UTC on ``today`` (call again to move to a later day)."""
        self._thaw()
        import caduceus.health

        for package in (caduceus, caduceus.health):  # the brief and other lazy modules read the date too
            for info in pkgutil.iter_modules(package.__path__):
                importlib.import_module(package.__name__ + "." + info.name)

        class _Meta(type):
            def __instancecheck__(cls, other):
                return isinstance(other, cls.__mro__[1])

        class Day(_dt.date, metaclass=_Meta):
            @classmethod
            def today(cls):
                return _dt.date(today.year, today.month, today.day)

        class Moment(_dt.datetime, metaclass=_Meta):
            @classmethod
            def now(cls, tz=None):
                noon = _dt.datetime(today.year, today.month, today.day, 12, tzinfo=_dt.timezone.utc)
                return noon.astimezone(tz) if tz else noon.replace(tzinfo=None)

        for name, module in list(sys.modules.items()):
            if name.startswith("caduceus"):
                for attr, real, fake in (("date", _dt.date, Day), ("datetime", _dt.datetime, Moment)):
                    if getattr(module, attr, None) is real:
                        setattr(module, attr, fake)
                        self._undo.append((module, attr, real))
        self.today = today

    def _thaw(self):
        for module, attr, real in self._undo:
            setattr(module, attr, real)
        self._undo = []

    def call(self, tool: str, **args) -> dict:
        from caduceus.tools import make_handler

        reply = json.loads(make_handler(tool, self.ctx)(args, session_id="main-1"))
        return reply

    def capture(self, **args) -> dict:
        return self.call("caduceus_capture", **args)

    def trend(self, **args) -> dict:
        return self.call("caduceus_trend", **args)

    def write(self, name: str, data) -> Path:
        path = self.root / name
        path.write_bytes(data if isinstance(data, bytes) else str(data).encode())
        return path


def close(a, b, *, rel=1e-6, abs_=1e-6) -> bool:
    return a is not None and b is not None and abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))


def speaks_of(answer, day):
    """The answer's notes that speak about *day*. A note about other days, or about today in general, excuses nothing."""
    said = []
    for note in answer.get("notes", ()):
        later = re.search(r"dated after today, from (\d{4}-\d\d-\d\d)", note)
        synced = re.search(r"days (?:from (\d{4}-\d\d-\d\d) )?may be", note)
        if (str(day) >= later[1] if later else (synced[1] or "") <= str(day) if synced else str(day) in note):
            said.append(note)
    return said
