import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest import mock

from helpers import TempCase

from code_unlimited import cli, doctor, installer, service_env

STATUS = {
    "service": "code-unlimited", "version": "0.1.0", "pid": 1234,
    "current": "2a09:bac5:47ee:1::1", "hops": 0, "failed_hops": 0,
    "last_hop": 0, "last_ok_hop": 0, "blacklist_count": 0,
    "usque_alive": True, "edge_alive": True, "rotating": False, "ready": True,
}


def status_with(**kw):
    d = dict(STATUS)
    d.update(kw)
    return d


class DoctorTest(TempCase):
    def setUp(self):
        super().setUp()
        (self.paths.package_dir).mkdir(parents=True)
        (self.paths.package_dir / "__init__.py").write_text('__version__ = "0.1.2"\n')
        self.paths.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.paths.config_file.write_text("{}", encoding="utf-8")
        installer.write_shims(self.paths, {}, lambda m: None)
        self.paths.bin_dir.mkdir(parents=True, exist_ok=True)
        self.paths.usque_bin.write_text("x")
        if os.name == "nt":
            self.paths.python_exe.parent.mkdir(parents=True, exist_ok=True)
            self.paths.python_exe.write_text("")
        service_env.apply_service_env(self.paths, {}, lambda m: None)
        self.lines = []

    def _run(self, status=STATUS, ports=True, trace_ip="2a09:bac5:47ee:1::1",
             real="/x/opencode", which=None):
        unit = self.paths.systemd_user_dir / "code-unlimited.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Unit]\n")
        active = mock.Mock(stdout="active\n", returncode=0, stderr="")
        with mock.patch.object(doctor, "control_status", return_value=status), \
                mock.patch.object(doctor, "port_open", return_value=ports), \
                mock.patch.object(doctor, "find_real_opencode", return_value=real), \
                mock.patch.object(doctor, "_which_opencode",
                                  return_value=str(self.paths.shim_path) if which is None else which), \
                mock.patch.object(doctor, "_read_usque_version", return_value="usque 5.0.0"), \
                mock.patch.object(doctor, "_systemctl", return_value=active):
            return doctor.run_doctor(self.paths, out=self.lines.append,
                                     trace_fn=lambda: trace_ip)

    def test_all_good(self):
        code = self._run()
        self.assertEqual(code, 0)
        self.assertTrue(any("[ok]  " in l and "daemon" in l for l in self.lines))
        self.assertTrue(any("IPv6 WARP is on" in l for l in self.lines))
        self.assertTrue(any("resolves to the code-unlimited shim" in l for l in self.lines))
        self.assertIn("doctor: everything looks good", self.lines[-1])

    def test_critical_failures(self):
        code = self._run(status=None, ports=False, trace_ip="", real="", which="")
        self.assertEqual(code, 1)
        fails = [l for l in self.lines if l.startswith("[fail]")]
        self.assertGreaterEqual(len(fails), 4)

    def test_foreign_path_is_warning(self):
        code = self._run(which="/usr/bin/opencode")
        self.assertEqual(code, 0)
        self.assertTrue(any("[warn]" in l and "code-unlimited run" in l for l in self.lines))

    def test_missing_or_wrong_service_env_fails(self):
        path = self.paths.opencode_service_config
        data = json.loads(path.read_text(encoding="utf-8"))
        data["env"]["HTTPS_PROXY"] = "http://wrong:1"
        path.write_text(json.dumps(data), encoding="utf-8")
        code = self._run()
        self.assertEqual(code, 1)
        self.assertTrue(any(l.startswith("[fail]") and "service env" in l for l in self.lines))

    def test_invalid_utf8_service_env_fails(self):
        self.paths.opencode_service_config.write_bytes(b"\xff\xfe")
        code = self._run()
        self.assertEqual(code, 1)
        self.assertTrue(any(l.startswith("[fail]") and "service env" in l for l in self.lines))


class CliTest(TempCase):
    def _out(self, fn, *a, **kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = fn(*a, **kw)
        return code, buf.getvalue()

    def test_help_and_version(self):
        code, out = self._out(cli.main, [])
        self.assertEqual(code, 0)
        self.assertIn("usage: code-unlimited", out)
        code, out = self._out(cli.main, ["--help"])
        self.assertEqual(code, 0)
        code, out = self._out(cli.main, ["version"])
        self.assertEqual((code, out.strip()), (0, "0.1.2"))

    def test_unknown_command(self):
        code, out = self._out(cli.main, ["frobnicate"])
        self.assertEqual(code, 2)
        self.assertIn("unknown command", out)

    def test_status(self):
        with mock.patch.object(cli, "control_status", return_value=STATUS):
            code, out = self._out(cli.cmd_status, self.paths)
        self.assertEqual(code, 0)
        self.assertIn('"service": "code-unlimited"', out)
        with mock.patch.object(cli, "control_status", return_value=None):
            code, out = self._out(cli.cmd_status, self.paths)
        self.assertEqual(code, 1)
        self.assertIn("not responding", out)

    def test_hop_success(self):
        seq = [status_with(),
               status_with(rotating=True),
               status_with(rotating=False, hops=1, current="2a09:bac5:47ee:2::1")]
        it = iter(seq)
        with mock.patch.object(cli, "control_status", side_effect=lambda *a, **k: next(it)), \
                mock.patch.object(cli, "_post", return_value=(202, {"accepted": True})), \
                mock.patch.object(cli.time, "sleep"):
            code, out = self._out(cli.cmd_hop, self.paths)
        self.assertEqual(code, 0)
        self.assertIn("rotated: 2a09:bac5:47ee:2::1 (hop #1)", out)

    def test_hop_daemon_down(self):
        with mock.patch.object(cli, "control_status", return_value=None):
            code, out = self._out(cli.cmd_hop, self.paths)
        self.assertEqual(code, 1)
        self.assertIn("not running", out)

    def test_hop_failure_is_reported_fast(self):
        seq = [status_with(),
               status_with(rotating=True),
               status_with(rotating=False, hops=0)]
        it = iter(seq)
        with mock.patch.object(cli, "control_status", side_effect=lambda *a, **k: next(it)), \
                mock.patch.object(cli, "_post", return_value=(202, {"accepted": True})), \
                mock.patch.object(cli.time, "sleep"):
            code, out = self._out(cli.cmd_hop, self.paths)
        self.assertEqual(code, 1)
        self.assertIn("without a new address", out)

    def test_start_already_running(self):
        with mock.patch.object(cli, "control_status", return_value=STATUS):
            code, out = self._out(cli.cmd_start, self.paths)
        self.assertEqual(code, 0)
        self.assertIn("already running", out)

    def test_start_spawns_daemon(self):
        calls = []
        with mock.patch.object(cli, "control_status", return_value=None), \
                mock.patch.object(cli, "spawn_daemon", side_effect=lambda p: calls.append(1) or True), \
                mock.patch.object(cli, "wait_daemon", return_value=STATUS):
            code, out = self._out(cli.cmd_start, self.paths)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [1])
        self.assertIn("started", out)

    def test_stop(self):
        seq = [status_with(), None]
        it = iter(seq)
        with mock.patch.object(cli, "control_status", side_effect=lambda *a, **k: next(it)), \
                mock.patch.object(cli, "_post", return_value=(200, {"stopping": True})):
            code, out = self._out(cli.cmd_stop, self.paths)
        self.assertEqual(code, 0)
        self.assertIn("stopped", out)

    def test_uninstall_requires_yes_when_not_tty(self):
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = False
        with mock.patch.object(cli.sys, "stdin", fake_stdin):
            code, out = self._out(cli.cmd_uninstall, self.paths, [])
        self.assertEqual(code, 1)
        self.assertIn("--yes", out)

    def test_uninstall_with_yes(self):
        with mock.patch.object(cli, "installer_uninstall", return_value=0) as un:
            code, _ = self._out(cli.cmd_uninstall, self.paths, ["--yes"])
        self.assertEqual(code, 0)
        un.assert_called_once_with(self.paths)


if __name__ == "__main__":
    unittest.main()
