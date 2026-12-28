import json
import os
import sqlite3
import unittest
from pathlib import Path

from helpers import TempCase, make_paths

from code_unlimited import resume as resume_mod
from code_unlimited.paths import bin_name


class FakePopenFactory:
    def __init__(self):
        self.calls = []
        self.next_pid = 1000

    def __call__(self, cmd, cwd=None, env=None):
        self.next_pid += 1
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "env": dict(env or {})})
        proc = type("FakeProc", (), {})()
        proc.pid = self.next_pid
        return proc


class FindRealOpencodeTest(TempCase):
    def _real_name(self):
        return bin_name("opencode", self.paths.windows)

    def test_shim_is_skipped_and_path_scan_finds_real(self):
        shim = self.paths.shim_path
        self.make_executable(shim, b"#!/bin/sh\n# code-unlimited-managed\nexec true\n")
        other = self.root / "otherbin"
        real = self.make_executable(other / self._real_name(), b"real-binary")
        env = {"PATH": str(self.paths.bin_dir) + os.pathsep + str(other)}
        found = resume_mod.find_real_opencode(self.paths, {}, env=env)
        self.assertEqual(Path(found).resolve(), real.resolve())

        # only our shim on PATH -> nothing found
        env_only_shim = {"PATH": str(self.paths.bin_dir)}
        self.assertEqual(resume_mod.find_real_opencode(self.paths, {}, env=env_only_shim), "")

    def test_priority_env_then_config_then_candidates(self):
        vendor = self.make_executable(self.paths.vendor_opencode_bin, b"vendor")
        home_bin = self.make_executable(self.paths.home / ".opencode" / "bin" / self._real_name(), b"home")
        suffix = ".exe" if self.paths.windows else ""
        cfg_bin = self.make_executable(self.root / ("cfg-oc" + suffix), b"cfg")
        env_bin = self.make_executable(self.root / ("env-oc" + suffix), b"env")
        shim = self.make_executable(self.paths.shim_path, b"# code-unlimited-managed\n")
        env = {"PATH": str(self.paths.bin_dir)}

        # config wins over ~/.opencode and vendor
        found = resume_mod.find_real_opencode(self.paths, {"real_opencode": str(cfg_bin)}, env=env)
        self.assertEqual(Path(found).resolve(), cfg_bin.resolve())
        # ~/.opencode/bin wins over vendor
        found = resume_mod.find_real_opencode(self.paths, {}, env=env)
        self.assertEqual(Path(found).resolve(), home_bin.resolve())
        # vendor works when ~/.opencode missing
        home_bin.unlink()
        found = resume_mod.find_real_opencode(self.paths, {}, env=env)
        self.assertEqual(Path(found).resolve(), vendor.resolve())
        # env override wins over config
        p2 = make_paths(self.home, real_bin_env=str(env_bin))
        found = resume_mod.find_real_opencode(p2, {"real_opencode": str(cfg_bin)}, env=env)
        self.assertEqual(Path(found).resolve(), env_bin.resolve())

    def test_legacy_lane_shim_also_skipped(self):
        shim = self.make_executable(self.paths.shim_path, b"#!/bin/sh\nexec zen-lane.sh\n")
        env = {"PATH": str(self.paths.bin_dir)}
        self.assertEqual(resume_mod.find_real_opencode(self.paths, {}, env=env), "")


class DesktopGuiDetectionTest(TempCase):
    def test_linux_packaged_gui_is_detected(self):
        gui = self.make_executable(self.root / "pkg" / "usr" / "bin" / "opencode", b"gui")
        profile = self.root / "pkg" / "usr" / "share" / "opencode" / "apparmor-profile"
        profile.parent.mkdir(parents=True)
        profile.write_text("abi <abi/4.0>,")
        self.assertTrue(resume_mod.is_desktop_gui(gui, windows=False))
        plain = self.make_executable(self.root / "other" / "opencode", b"cli")
        self.assertFalse(resume_mod.is_desktop_gui(plain, windows=False))
        found = resume_mod.find_real_opencode(
            make_paths(self.home, opencode_config_dir=self.root / "cfg"),
            {}, env={"PATH": str(gui.parent)})
        if os.name != "nt":
            self.assertEqual(found, "")

    def test_windows_desktop_install_root_is_detected(self):
        root = self.root / "Programs" / "OpenCode"
        exe = root / "OpenCode.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"gui")
        resources = root / "resources"
        resources.mkdir()
        (resources / "opencode-cli.exe").write_bytes(b"cli")
        self.assertTrue(resume_mod.is_desktop_gui(exe, windows=True))
        self.assertFalse(resume_mod.is_desktop_gui(self.root / "bin" / "opencode.exe", windows=True))

        pair_gui = self.root / "Local" / "Programs" / "OpenCode Beta" / "opencode.exe"
        pair_gui.parent.mkdir(parents=True)
        pair_gui.write_bytes(b"gui")
        self.assertTrue(resume_mod.is_desktop_gui(pair_gui, windows=True))
        self.assertTrue(resume_mod.is_desktop_gui(root / "opencode-desktop.exe", windows=True))
        portable = self.root / "Programs" / "opencode-cli" / "opencode.exe"
        portable.parent.mkdir(parents=True)
        portable.write_bytes(b"cli")
        self.assertFalse(resume_mod.is_desktop_gui(portable, windows=True))


class BuildEnvTest(unittest.TestCase):
    def test_build_proxy_env(self):
        base = {"PATH": "/bin", "ALL_PROXY": "socks5://x", "all_proxy": "socks5://y",
                "HTTPS_PROXY": "http://old:1", "NO_PROXY": "*"}
        env = resume_mod.build_proxy_env(base, "http://127.0.0.1:41000")
        for k in ("ALL_PROXY", "all_proxy"):
            self.assertNotIn(k, env)
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            self.assertEqual(env[k], "http://127.0.0.1:41000")
        self.assertEqual(env["NO_PROXY"], "127.0.0.1,localhost,::1")
        self.assertEqual(env["no_proxy"], "127.0.0.1,localhost,::1")
        self.assertEqual(env["PATH"], "/bin")
        self.assertNotIn("HTTP_PROXY", base)  # original untouched


class ResumerTest(TempCase):
    def setUp(self):
        super().setUp()
        self.oc = self.make_executable(self.paths.vendor_opencode_bin, b"real-opencode")
        self.config = {"real_opencode": str(self.oc)}
        self.factory = FakePopenFactory()
        self.logs = []
        self.now = 1_800_000_000.0
        self.alive = set()
        self.terminated = []

    def make_resumer(self, clock=None):
        return resume_mod.Resumer(
            self.paths,
            logger=self.logs.append,
            config=self.config,
            popen_factory=self.factory,
            pid_alive_fn=lambda pid: pid in self.alive,
            terminate_fn=lambda pid: self.terminated.append(pid),
            clock=clock or (lambda: self.now),
            base_env={"PATH": str(self.paths.bin_dir), "ALL_PROXY": "socks5://blocked",
                      "KEEP": "1"},
        )

    def _insert_stuck(self, con, sid, directory, now_ms, data='{"error":"provider.free-limit"}'):
        con.execute("INSERT INTO session_message VALUES (?,?,?,?,?)",
                    (sid, 1, "idle", now_ms, data))
        con.execute("INSERT INTO session_v2 VALUES (?,?)", (sid, str(directory)))

    def test_resume_sessions_uses_proxy_env_cwd_and_tracking(self):
        con, db = self.make_open_db()
        proj = self.root / "proj"
        proj.mkdir()
        self._insert_stuck(con, "ses_abc", proj, int(self.now * 1000) - 5000)
        con.commit()
        con.close()
        res = self.make_resumer().resume()
        self.assertEqual(res.sent, 1)
        self.assertEqual(res.sessions, ["ses_abc"])
        self.assertFalse(res.fallback)
        self.assertEqual(len(self.factory.calls), 1)
        call = self.factory.calls[0]
        self.assertEqual(call["cmd"], [str(self.oc), "run", "--session", "ses_abc", "continue"])
        self.assertEqual(call["cwd"], str(proj))
        self.assertEqual(call["env"]["HTTPS_PROXY"], self.paths.proxy_url)
        self.assertEqual(call["env"]["HTTP_PROXY"], self.paths.proxy_url)
        self.assertNotIn("ALL_PROXY", call["env"])
        self.assertEqual(call["env"]["NO_PROXY"], "127.0.0.1,localhost,::1")
        self.assertEqual(call["env"]["KEEP"], "1")
        tracked = json.loads(self.paths.resuming_file.read_text())
        self.assertEqual(tracked["ses_abc"]["pid"], self.factory.next_pid)
        self.assertTrue(any("sent 'continue' to 1 of 1" in m for m in self.logs))

    def test_resume_fallback_latest_chat(self):
        res = self.make_resumer().resume()
        self.assertTrue(res.fallback)
        self.assertEqual(res.sent, 1)
        call = self.factory.calls[0]
        self.assertEqual(call["cmd"], [str(self.oc), "run", "--continue", "continue"])
        self.assertIsNone(call["cwd"])
        tracked = json.loads(self.paths.resuming_file.read_text())
        self.assertIn("@latest", tracked)
        self.assertTrue(any("latest chat" in m for m in self.logs))

    def test_kill_stale_tracks_pids_old_age_and_same_sid(self):
        con, db = self.make_open_db()
        proj = self.root / "proj"
        proj.mkdir()
        self._insert_stuck(con, "s1", proj, int(self.now * 1000) - 1000)
        con.commit()
        con.close()
        self.now = 10_000.0
        self.paths.resuming_file.parent.mkdir(parents=True, exist_ok=True)
        self.paths.resuming_file.write_text(json.dumps({
            "s1": {"pid": 501, "started": self.now - 10},       # same sid -> kill
            "old": {"pid": 502, "started": self.now - 2000},    # too old -> kill
            "recent": {"pid": 503, "started": self.now - 5},    # keep
            "dead": {"pid": 504, "started": self.now - 5},      # not alive -> drop
        }))
        self.alive = {501, 502, 503}
        self.make_resumer().resume()
        self.assertCountEqual(self.terminated, [501, 502])
        tracked = json.loads(self.paths.resuming_file.read_text())
        self.assertIn("recent", tracked)
        self.assertIn("s1", tracked)
        self.assertEqual(tracked["s1"]["pid"], self.factory.next_pid)
        self.assertNotIn("old", tracked)
        self.assertNotIn("dead", tracked)

    def test_drafts_only_cli_db_is_cleared(self):
        cli_drafts = self.paths.opencode_drafts
        cli_drafts.parent.mkdir(parents=True, exist_ok=True)
        desktop = self.paths.home / ".config" / "ai.opencode.desktop" / "drafts.sqlite"
        desktop.parent.mkdir(parents=True, exist_ok=True)
        for db in (cli_drafts, desktop):
            c = sqlite3.connect(str(db))
            c.execute("CREATE TABLE state (key TEXT, value TEXT)")
            c.executemany("INSERT INTO state VALUES (?,?)", [("free-limit", "1"), ("theme", "dark")])
            c.commit()
            c.close()
        self.make_resumer().resume()
        c = sqlite3.connect(str(cli_drafts))
        self.assertEqual({r[0] for r in c.execute("SELECT key FROM state")}, {"theme"})
        c.close()
        c = sqlite3.connect(str(desktop))
        self.assertEqual({r[0] for r in c.execute("SELECT key FROM state")}, {"free-limit", "theme"})
        c.close()

    def test_missing_opencode_logs_and_does_not_spawn(self):
        p2 = make_paths(self.root / "emptyhome")
        p2.home.mkdir()
        r = resume_mod.Resumer(p2, logger=self.logs.append, config={}, popen_factory=self.factory,
                               base_env={"PATH": ""})
        res = r.resume()
        self.assertEqual(res.sent, 0)
        self.assertEqual(self.factory.calls, [])
        self.assertTrue(any("wasn't found" in m for m in self.logs))


if __name__ == "__main__":
    unittest.main()
