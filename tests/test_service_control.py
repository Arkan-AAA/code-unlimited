import unittest
from types import SimpleNamespace
from unittest import mock

from code_unlimited import service_control


class ServiceControlTest(unittest.TestCase):
    def _proc(self, rc=0, out="", err=""):
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    def test_is_running_parses_url_and_stopped(self):
        with mock.patch.object(service_control.subprocess, "run",
                               return_value=self._proc(out="http://127.0.0.1:4096\n")) as run:
            self.assertTrue(service_control.is_running("/x/opencode"))
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["/x/opencode", "service", "status"])
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["timeout"], 15.0)
        with mock.patch.object(service_control.subprocess, "run",
                               return_value=self._proc(out="stopped\n")):
            self.assertFalse(service_control.is_running("/x/opencode"))

    def test_restart_and_stop_commands_and_errors(self):
        with mock.patch.object(service_control.subprocess, "run",
                               return_value=self._proc(out="http://127.0.0.1:4096\n")) as run:
            service_control.restart("/x/opencode")
            self.assertEqual(run.call_args[0][0], ["/x/opencode", "service", "restart"])
            self.assertEqual(run.call_args[1]["timeout"], 120.0)
        with mock.patch.object(service_control.subprocess, "run",
                               return_value=self._proc(rc=1, err="boom")):
            with self.assertRaises(service_control.ServiceControlError) as ctx:
                service_control.stop("/x/opencode")
        self.assertIn("boom", str(ctx.exception))
        with mock.patch.object(service_control.subprocess, "run", side_effect=OSError("no")):
            with self.assertRaises(service_control.ServiceControlError):
                service_control.restart("/x/opencode")
