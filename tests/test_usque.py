import os
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from helpers import TempCase

from code_unlimited import usque


class RegisterTest(TempCase):
    def test_register_success_backs_up_and_cleans_env(self):
        cfg = self.paths.usque_config
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("old-config")
        seen = {}

        def runner(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            seen["existed_at_call"] = cfg.exists()
            prev = cfg.with_name(cfg.name + ".prev")
            seen["prev_at_call"] = prev.read_text() if prev.exists() else None
            cfg.write_text('{"new": true}')
            return SimpleNamespace(returncode=0)

        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://bad", "https_proxy": "http://bad2",
                                          "ALL_PROXY": "socks5://bad", "KEEP_ME": "1"}):
            ok = usque.register(self.paths.usque_bin, cfg, runner=runner, sleeper=lambda s: None)
        self.assertTrue(ok)
        self.assertEqual(seen["cmd"], [str(self.paths.usque_bin), "register", "-c", str(cfg)])
        self.assertEqual(seen["kwargs"]["input"], b"y\n")
        self.assertFalse(seen["existed_at_call"])
        self.assertEqual(seen["prev_at_call"], "old-config")
        env = seen["kwargs"]["env"]
        for key in usque.PROXY_ENV_KEYS:
            self.assertNotIn(key, env)
        self.assertEqual(env["KEEP_ME"], "1")
        self.assertEqual(cfg.read_text(), '{"new": true}')
        self.assertFalse(cfg.with_name(cfg.name + ".prev").exists())
        if os.name != "nt":
            self.assertEqual(os.stat(cfg).st_mode & 0o777, 0o600)

    def test_register_retries_then_succeeds(self):
        calls = []
        sleeps = []

        def runner(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return SimpleNamespace(returncode=1)
            self.paths.usque_config.write_text("ok")
            return SimpleNamespace(returncode=0)

        ok = usque.register(self.paths.usque_bin, self.paths.usque_config, attempts=3,
                            runner=runner, sleeper=sleeps.append)
        self.assertTrue(ok)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(sleeps), 1)

    def test_register_failure_restores_prev(self):
        cfg = self.paths.usque_config
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("old-config")

        def runner(cmd, **kwargs):
            return SimpleNamespace(returncode=1)

        ok = usque.register(self.paths.usque_bin, cfg, attempts=2, runner=runner,
                            sleeper=lambda s: None)
        self.assertFalse(ok)
        self.assertEqual(cfg.read_text(), "old-config")
        self.assertFalse(cfg.with_name(cfg.name + ".prev").exists())

    def test_register_failure_without_prev_removes_partial(self):
        cfg = self.paths.usque_config

        def runner(cmd, **kwargs):
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text("partial")
            return SimpleNamespace(returncode=1)

        ok = usque.register(self.paths.usque_bin, cfg, attempts=1, runner=runner,
                            sleeper=lambda s: None)
        self.assertFalse(ok)
        self.assertFalse(cfg.exists())

    def test_register_timeout_is_failure(self):
        calls = []

        def runner(cmd, **kwargs):
            calls.append(1)
            raise subprocess.TimeoutExpired(cmd, 45)

        ok = usque.register(self.paths.usque_bin, self.paths.usque_config, attempts=2,
                            runner=runner, sleeper=lambda s: None)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 2)


class FakeProc:
    def __init__(self):
        self.returncode = None
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class UsqueProcessTest(TempCase):
    def test_command_and_lifecycle(self):
        created = []

        def popen(cmd, **kwargs):
            proc = FakeProc()
            created.append((cmd, kwargs, proc))
            return proc

        up = usque.UsqueProcess(self.paths, popen=popen)
        cmd = up.command()
        self.assertEqual(cmd[0], str(self.paths.usque_bin))
        self.assertEqual(cmd[1:3], ["http-proxy", "-c"])
        self.assertEqual(cmd[3], str(self.paths.usque_config))
        self.assertEqual(cmd[4:], ["-b", "127.0.0.1", "-p", str(self.paths.usque_port)])
        self.assertFalse(up.alive())
        up.start()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0][0], cmd)
        self.assertTrue(up.alive())
        up.stop()
        self.assertFalse(up.alive())
        self.assertTrue(created[0][2].terminated)
        self.assertTrue(self.paths.usque_log.exists())
        # stop when already stopped is safe
        up.stop()

    def test_command_http2_uses_custom_sni(self):
        up = usque.UsqueProcess(self.paths, transport=usque.TRANSPORT_HTTP2)
        cmd = up.command()
        self.assertEqual(
            cmd[4:],
            ["-b", "127.0.0.1", "-p", str(self.paths.usque_port),
             "--http2", "-s", "cloudflare.com"],
        )

    def test_set_transport_updates_command(self):
        up = usque.UsqueProcess(self.paths)
        up.set_transport(usque.TRANSPORT_HTTP2, "cloudflare.com")
        self.assertEqual(
            up.command()[4:],
            ["-b", "127.0.0.1", "-p", str(self.paths.usque_port),
             "--http2", "-s", "cloudflare.com"],
        )
        up.set_transport()
        self.assertEqual(
            up.command()[4:],
            ["-b", "127.0.0.1", "-p", str(self.paths.usque_port)],
        )


if __name__ == "__main__":
    unittest.main()
