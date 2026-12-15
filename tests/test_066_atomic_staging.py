"""Temporary persistence files must stay outside the HA backup input tree."""
import ast
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile, TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import heating_learning_windows as learning

ROOT = Path(__file__).resolve().parents[1]
CLIMATE = ROOT / "apps/heating_ai/heating_climate.py"
PRODUCTION = ROOT / "custom_components/heating_ai_legacy/production.py"

def method(path, name):
    node = next(n for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                if isinstance(n, ast.FunctionDef) and n.name == name)
    namespace = dict(globals(), TELEMETRY_MAX_BYTES=32*1024*1024,
                     TELEMETRY_RETAIN_BYTES=24*1024*1024)
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace[name]

class AtomicStagingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.data = root / "data"
        self.data.mkdir()
        self.staging = root / ".cache"
        self.staging.mkdir()
        self.controller = SimpleNamespace(
            cfg={"atomic_staging_dir": str(self.staging)}, memory={},
            model={"version": 6}, weather=[], statefile=self.data/"state.json",
            telemetry=self.data/"telemetry.jsonl", now=lambda: datetime(2026, 12, 15, tzinfo=timezone.utc),
            _learning_status={}, log=lambda *a, **kw: None)
        self.save = method(CLIMATE, "save")
        self.append = method(CLIMATE, "append_telemetry")
        self.learn = method(PRODUCTION, "_commit_learning_model")
        history = method(PRODUCTION, "_learning_history")
        self.controller._learning_history = lambda *a: history(self.controller, *a)

    def capture(self, action):
        real_replace = os.replace
        sources = []
        def replace(source, target):
            sources.append(Path(source))
            real_replace(source, target)
        with patch("os.replace", side_effect=replace):
            action()
        self.assertTrue(sources)
        self.assertTrue(all(source.parent == self.staging for source in sources), sources)
        self.assertFalse(any(self.staging.iterdir()))

    def test_state_staging(self):
        c = self.controller
        c.memory["label"] = "Unicode"
        self.capture(lambda: self.save(c))
        self.assertEqual(json.loads(c.statefile.read_text()), c.memory)

    def test_retention_staging(self):
        c = self.controller
        c.telemetry.write_text("".join(json.dumps({"ts": i, "x": "y"*30})+"\n" for i in range(12)))
        self.capture(lambda: self.append(c, {"ts": 12}, maximum=c.telemetry.stat().st_size+1, retain=150))
        self.assertEqual(json.loads(c.telemetry.read_text().splitlines()[-1]), {"ts": 12})
        self.assertLessEqual(c.telemetry.stat().st_size, 150)

    def test_learning_staging(self):
        c = self.controller
        self.capture(lambda: self.assertTrue(self.learn(c, {"version":7},
            {"last_successful_learning":1}, "accepted", "test")))
        saved = json.loads(c.statefile.read_text())
        self.assertEqual(saved["model"]["version"], 7)
        self.assertEqual(saved["online_learning"]["drift_ledger"]["complete_from"], c.now().timestamp())

    def test_no_staging_configuration(self):
        c = self.controller
        c.cfg = {}
        self.save(c)
        self.assertEqual(json.loads(c.statefile.read_text())["model"], c.model)

    def test_missing_staging_directory(self):
        c = self.controller
        self.staging.rmdir()
        self.save(c)
        self.assertEqual(json.loads(c.statefile.read_text())["model"], c.model)
        self.assertTrue(self.learn(c, {"version":7}, {"last_successful_learning":1}, "accepted", "test"))
        self.assertEqual(json.loads(c.statefile.read_text())["model"]["version"], 7)

    def test_failed_learning_preserves_model(self):
        c = self.controller
        self.save(c)
        old = c.statefile.read_bytes()
        with patch("os.replace", side_effect=OSError("injected")):
            self.assertFalse(self.learn(c, {"version":7}, {"last_successful_learning":1}, "accepted", "test"))
        self.assertEqual(c.statefile.read_bytes(), old)
        self.assertEqual(c.model["version"], 6)
        self.assertFalse(any(self.staging.iterdir()))
