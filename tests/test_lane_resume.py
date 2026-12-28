"""Tests for lane readiness timeout and auto-resume fallback gating."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1]
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

from code_unlimited import lane, resume
from code_unlimited.paths import Paths


class LaneTimeoutTests(unittest.TestCase):
    def test_wait_ready_waits_up_to_30s(self):
        clock = {"t": 0.0}

        def mono():
            return clock["t"]

        def sleep(dt):
            clock["t"] += dt

        def status_fn():
            return {"ready": clock["t"] >= 20.0}

        paths = SimpleNamespace(listen_port=40000)
        with patch.object(lane.time, "monotonic", side_effect=mono), \
                patch.object(lane.time, "sleep", side_effect=sleep), \
                patch.object(lane.procs, "port_open", return_value=True):
            result = lane.wait_ready(paths, {"ready": False}, status_fn=status_fn)
        self.assertIsNotNone(result)
        self.assertTrue(result["ready"])


class ResumeFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.paths = Paths(
            home=root,
            data=root / "data",
            config=root / "config",
            bin_dir=root / "bin",
            opencode_data=root / "opencode",
            opencode_config_dir=root / ".config" / "opencode",
            opencode_state_dir=root / ".local" / "state" / "opencode",
        )
        self.logs = []
        self.launched = []

        def fake_popen(cmd, cwd=None, env=None):
            self.launched.append(cmd)
            return SimpleNamespace(pid=0)

        self.resumer = resume.Resumer(
            self.paths, logger=self.logs.append, config={},
            popen_factory=fake_popen, base_env={},
        )

    def run_resume(self, allow_fallback):
        with patch.object(resume, "find_real_opencode", return_value="/bin/true"):
            return self.resumer.resume("proxy", allow_fallback=allow_fallback)

    def test_no_fallback_when_not_allowed(self):
        result = self.run_resume(False)
        self.assertEqual(self.launched, [])
        self.assertEqual(result.sent, 0)
        self.assertTrue(any("nothing to continue" in line for line in self.logs))

    def test_fallback_runs_when_allowed(self):
        result = self.run_resume(True)
        self.assertEqual(
            self.launched, [["/bin/true", "run", "--continue", "continue"]]
        )
        self.assertTrue(result.fallback)
        self.assertEqual(result.sent, 1)


if __name__ == "__main__":
    unittest.main()
