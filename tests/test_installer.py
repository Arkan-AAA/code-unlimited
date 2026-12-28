import io
import json
import os
import shutil
import socket
import tarfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from helpers import TempCase, make_paths

from code_unlimited import config as config_mod
from code_unlimited import installer, service_env
from code_unlimited.paths import Paths


def make_zip(path: Path, member: str, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, data)
    return path


def make_tar(path: Path, member: str, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return path


class ArchTest(unittest.TestCase):
    def test_arch_key(self):
        for name in ("x86_64", "AMD64", "x64"):
            self.assertEqual(installer.arch_key(name), "x64")
        for name in ("aarch64", "arm64", "ARM64"):
            self.assertEqual(installer.arch_key(name), "arm64")
        with self.assertRaises(installer.InstallerError):
            installer.arch_key("riscv64")

    def test_usque_platform(self):
        with mock.patch.object(installer.os, "name", "nt"):
            self.assertEqual(installer.usque_platform("AMD64"), "windows_amd64")
        with mock.patch.object(installer.os, "name", "posix"):
            self.assertEqual(installer.usque_platform("aarch64"), "linux_arm64")


class PthTest(TempCase):
    def test_patch_preserves_crlf_and_is_idempotent(self):
        pdir = self.root / "python"
        pdir.mkdir()
        pth = pdir / "python313._pth"
        pth.write_bytes(b"python313.zip\r\n.\r\n\r\n# Uncomment\r\n#import site\r\n")
        installer._patch_pth(pdir)
        data = pth.read_bytes()
        self.assertIn(b".\r\n..\\app\r\n", data)
        self.assertNotIn(b"\n", data.replace(b"\r\n", b""))
        installer._patch_pth(pdir)
        self.assertEqual(pth.read_bytes().count(b"..\\app"), 1)

    def test_patch_lf_file_and_missing_dot(self):
        pdir = self.root / "python2"
        pdir.mkdir()
        pth = pdir / "python313._pth"
        pth.write_text("python313.zip\n", encoding="utf-8")
        installer._patch_pth(pdir)
        self.assertIn("..\\app\n", pth.read_text(encoding="utf-8"))

    def test_patch_requires_pth(self):
        pdir = self.root / "python3"
        pdir.mkdir()
        with self.assertRaises(installer.InstallerError):
            installer._patch_pth(pdir)


class PathBlockTest(TempCase):
    def test_upsert_is_idempotent_and_removes(self):
        profile = self.home / ".profile"
        installer._upsert_block(profile)
        installer._upsert_block(profile)
        text = profile.read_text(encoding="utf-8")
        self.assertEqual(text.count(installer.PATH_BEGIN), 1)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', text)
        self.assertTrue(installer._remove_block(profile))
        self.assertNotIn(installer.PATH_BEGIN, profile.read_text(encoding="utf-8"))
        self.assertFalse(installer._remove_block(profile))

    def test_block_replaces_old_body_and_keeps_other_text(self):
        profile = self.home / ".profile"
        profile.write_text("export FOO=1\n" + installer.PATH_BEGIN +
                           "\nexport PATH=/old:$PATH\n" + installer.PATH_END + "\nalias x=y\n",
                           encoding="utf-8")
        installer._upsert_block(profile)
        text = profile.read_text(encoding="utf-8")
        self.assertIn("export FOO=1", text)
        self.assertIn("alias x=y", text)
        self.assertIn("$HOME/.local/bin", text)
        self.assertNotIn("/old", text)

    def test_profile_targets_existing_files_and_fish(self):
        (self.home / ".bashrc").write_text("", encoding="utf-8")
        (self.home / ".zshrc").write_text("", encoding="utf-8")
        targets = installer.profile_targets(self.paths)
        names = {p.name for p, _ in targets}
        self.assertIn(".profile", names)
        self.assertIn(".bashrc", names)
        self.assertIn(".zshrc", names)
        self.assertNotIn(".bash_profile", names)
        fish = self.home / ".config" / "fish"
        fish.mkdir(parents=True)
        targets = installer.profile_targets(self.paths)
        self.assertIn("code-unlimited.fish", {p.name for p, _ in targets})

    def test_linux_path_add_and_remove(self):
        cfg = {}
        (self.home / ".bashrc").write_text("export EDITOR=vim\n", encoding="utf-8")
        logs = []
        installer.linux_path_add(self.paths, cfg, logs.append)
        self.assertTrue(cfg["path_modified"])
        self.assertEqual(len(cfg["profile_blocks"]), 2)  # .profile + .bashrc
        installer.linux_path_add(self.paths, cfg, logs.append)
        self.assertEqual(len(cfg["profile_blocks"]), 2)
        self.assertEqual((self.home / ".profile").read_text().count(installer.PATH_BEGIN), 1)
        installer.linux_path_remove(self.paths, cfg, logs.append)
        self.assertEqual(cfg["profile_blocks"], [])
        self.assertNotIn(installer.PATH_BEGIN, (self.home / ".profile").read_text())
        self.assertNotIn(installer.PATH_BEGIN, (self.home / ".bashrc").read_text())
        self.assertIn("export EDITOR=vim", (self.home / ".bashrc").read_text())

    def test_fish_file_removed_when_only_block(self):
        fish_dir = self.home / ".config" / "fish"
        fish_dir.mkdir(parents=True)
        fish_file = fish_dir / "conf.d" / "code-unlimited.fish"
        installer._upsert_block(fish_file, fish=True)
        self.assertIn("fish_add_path", fish_file.read_text())
        self.assertTrue(installer._remove_block(fish_file))
        self.assertFalse(fish_file.exists())


class ShimTest(TempCase):
    def test_write_shims_and_displacement(self):
        foreign = self.paths.shim_path
        foreign.parent.mkdir(parents=True)
        foreign.write_text("#!/bin/sh\necho old-opencode\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(foreign, 0o755)
        cfg = {}
        logs = []
        installer.write_shims(self.paths, cfg, logs.append)
        self.assertIn("displaced_opencode", cfg)
        backup = Path(cfg["displaced_opencode"])
        self.assertTrue(backup.is_file())
        if os.name != "nt":
            self.assertEqual(cfg.get("real_opencode"), str(backup))
        else:
            # a .bak.<ts> file is not an .exe, so it must not be used as real opencode
            self.assertNotIn("real_opencode", cfg)
        self.assertTrue(installer.is_shim(self.paths.shim_path))
        self.assertTrue(installer.is_shim(self.paths.cli_shim_path))
        self.assertIn("code-unlimited-managed", self.paths.shim_path.read_text())
        if os.name != "nt":
            self.assertTrue(os.access(self.paths.shim_path, os.X_OK))
            self.assertIn("exec python3 -m code_unlimited lane", self.paths.shim_path.read_text())
        else:
            self.assertIn("-m code_unlimited lane %*", self.paths.shim_path.read_text())

    def test_existing_own_shim_is_overwritten_not_backed_up(self):
        self.paths.bin_dir.mkdir(parents=True)
        self.paths.shim_path.write_text(
            ("@echo off\r\nrem code-unlimited-managed\r\nexit /b 0\r\n"
             if os.name == "nt" else "#!/bin/sh\n# code-unlimited-managed\nexit 0\n"))
        cfg = {}
        installer.write_shims(self.paths, cfg, lambda m: None)
        self.assertNotIn("displaced_opencode", cfg)
        self.assertIn("lane", self.paths.shim_path.read_text())


class GuardTest(TempCase):
    def test_legacy_markers(self):
        self.assertEqual(installer.check_legacy(self.paths), [])
        legacy = self.home / ".local" / "share" / "opencode-unlimited" / "scripts" / "zen-guard.sh"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("#!/bin/sh\n")
        unit = self.paths.systemd_user_dir / "usque-warp-proxy.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Unit]\n")
        found = installer.check_legacy(self.paths)
        self.assertEqual(len(found), 2)
        self.assertIn(str(legacy), found)
        self.assertIn(str(unit), found)

    def test_port_conflicts_with_foreign_listener(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", self.paths.listen_port))
        blocker.listen(1)
        try:
            conflicts = installer.port_conflicts(self.paths)
            self.assertTrue(any(port == self.paths.listen_port for port, _ in conflicts))
        finally:
            blocker.close()
        with mock.patch.object(installer, "control_status",
                               return_value={"service": "code-unlimited"}):
            self.assertEqual(installer.port_conflicts(self.paths), [])


class InstallAppTest(TempCase):
    def _source(self, with_pkg=True):
        src = self.root / "release"
        pkg = src / "code_unlimited"
        pkg.mkdir(parents=True)
        if with_pkg:
            (pkg / "__init__.py").write_text('__version__ = "9.9.9"\n')
            (pkg / "mod.py").write_text("x = 1\n")
        return src

    def test_install_app_copies_and_replaces(self):
        src = self._source()
        logs = []
        installer.install_app(self.paths, src, logs.append)
        self.assertTrue((self.paths.package_dir / "__init__.py").is_file())
        # stale marker from an older version must disappear
        (self.paths.package_dir / "stale.py").write_text("old")
        installer.install_app(self.paths, src, logs.append)
        self.assertFalse((self.paths.package_dir / "stale.py").exists())

    def test_install_app_rejects_bad_source(self):
        src = self.root / "release"
        (src / "code_unlimited").mkdir(parents=True)
        with self.assertRaises(installer.InstallerError):
            installer.install_app(self.paths, src, lambda m: None)
        self.assertFalse(self.paths.app_dir.exists())


class FakeDaemon:
    status = {"service": "code-unlimited", "pid": 999, "hops": 0,
              "current": "2a09:bac5:1::1", "ready": True, "version": "0.1.0",
              "rotating": False}


class FullInstallTest(TempCase):
    def setUp(self):
        super().setUp()
        self.logs = []
        self.usque_zip = make_zip(self.root / "usque.zip", "usque", b"fake-usque-binary")
        self.oc_tar = make_tar(self.root / "oc.tar.gz", "opencode", b"fake-opencode")
        self.oc_zip = make_zip(self.root / "oc.zip", "opencode.exe", b"fake-opencode")
        self.downloads = []
        self.win_path_calls = []

    def fake_http_get(self, url, dest, timeout=300.0, log=None):
        self.downloads.append(url)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if "usque" in url:
            src = self.usque_zip
        elif url.endswith(".zip"):
            src = self.oc_zip
        else:
            src = self.oc_tar
        shutil.copyfile(src, dest)

    def fake_download_verified(self, url, dest, expected, log=None, attempts=2):
        self.fake_http_get(url, dest, log=log)

    def fake_windows_path_add(self, paths, cfg, log):
        self.win_path_calls.append(str(paths.bin_dir))
        cfg["path_modified"] = True

    def _source(self):
        src = self.root / "release"
        pkg = src / "code_unlimited"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text('__version__ = "0.1.1"\n')
        return src

    def run_install(self, **kwargs):
        patches = [
            mock.patch.object(installer, "http_get", side_effect=self.fake_http_get),
            mock.patch.object(installer, "download_verified",
                              side_effect=self.fake_download_verified),
            mock.patch.object(installer, "find_real_opencode", return_value=""),
            mock.patch.object(installer, "ensure_python",
                              side_effect=lambda p, c, l: c.update(installed_python=True)),
            mock.patch.object(installer, "windows_path_add",
                              side_effect=self.fake_windows_path_add),
            mock.patch.object(installer, "spawn_daemon", return_value=True),
            mock.patch.object(installer, "wait_daemon", return_value=dict(FakeDaemon.status)),
            mock.patch.object(installer, "wait_ready", return_value=dict(FakeDaemon.status)),
            mock.patch("code_unlimited.doctor.run_doctor", return_value=0),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return installer.install(self.paths, self._source(), log=self.logs.append, **kwargs)

    def test_full_offline_install(self):
        code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 0)
        self.assertTrue((self.paths.package_dir / "__init__.py").is_file())
        self.assertTrue(self.paths.usque_bin.is_file())
        self.assertTrue(self.paths.vendor_opencode_bin.is_file())
        self.assertTrue(installer.is_shim(self.paths.shim_path))
        cfg = config_mod.load_config(self.paths)
        self.assertTrue(cfg["installed_usque"])
        self.assertTrue(cfg["installed_opencode"])
        self.assertEqual(cfg["autostart_kind"], "")
        self.assertFalse(cfg["path_modified"])
        self.assertEqual(cfg["version"], "0.1.1")
        self.assertTrue(any("usque" in url for url in self.downloads))
        self.assertTrue(any("opencode.ai" in url for url in self.downloads))
        svc = json.loads(self.paths.opencode_service_config.read_text(encoding="utf-8"))
        self.assertEqual(svc["env"]["HTTPS_PROXY"], self.paths.proxy_url)
        self.assertEqual(cfg["service_env"]["path"], str(self.paths.opencode_service_config))
        self.assertTrue(any("OpenCode Desktop" in m for m in self.logs))

    def test_install_merges_existing_service_json(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"password": "pw", "env": {"KEEP": "1"}}), encoding="utf-8")
        code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 0)
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["password"], "pw")
        self.assertEqual(data["env"]["KEEP"], "1")
        self.assertEqual(data["env"]["HTTPS_PROXY"], self.paths.proxy_url)

    def test_install_with_broken_service_json_warns_and_continues(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        for raw in (b"{bad", b"\xff\xfe"):
            with self.subTest(raw=raw):
                self.logs.clear()
                p.write_bytes(raw)
                code = self.run_install(no_autostart=True, no_path=True)
                self.assertEqual(code, 0)
                self.assertEqual(p.read_bytes(), raw)
                self.assertTrue(any("service env was not configured" in m for m in self.logs))
                saved = json.loads(self.paths.config_file.read_text(encoding="utf-8"))
                self.assertFalse(saved.get("service_env"))
                self.assertTrue(installer.is_shim(self.paths.shim_path))
                self.assertTrue(self.paths.vendor_opencode_bin.is_file())

    def test_install_persists_service_env_backup_before_writing_service_json(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text('{"password": "pw"}', encoding="utf-8")
        observed = []
        real_save = installer.save_config

        def checking_save(paths, cfg):
            if cfg.get("service_env"):
                observed.append(json.loads(p.read_text(encoding="utf-8")).get("env"))
            real_save(paths, cfg)

        with mock.patch.object(installer, "save_config", side_effect=checking_save):
            code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 0)
        self.assertTrue(observed)
        self.assertIsNone(observed[0])
        self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["env"]["HTTPS_PROXY"],
                         self.paths.proxy_url)

    def test_install_aborts_on_legacy(self):
        legacy = self.home / ".local" / "share" / "opencode-unlimited" / "scripts" / "zen-guard.sh"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("#!/bin/sh\n")
        code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 2)
        self.assertFalse(self.paths.app_dir.exists())
        self.assertTrue(any("legacy" in m for m in self.logs))

    def test_install_aborts_on_foreign_port(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", self.paths.listen_port))
        blocker.listen(1)
        try:
            code = self.run_install(no_autostart=True, no_path=True)
        finally:
            blocker.close()
        self.assertEqual(code, 2)
        self.assertFalse(self.paths.app_dir.exists())
        self.assertTrue(any("already used" in m for m in self.logs))

    def test_reinstall_keeps_existing_usque_and_state(self):
        code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 0)
        self.paths.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.paths.state_file.write_text(json.dumps({"hops": 5, "burnt_until": {}}))
        self.downloads.clear()
        code = self.run_install(no_autostart=True, no_path=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.paths.state_file.read_text())["hops"], 5)
        self.assertFalse(any("usque" in url for url in self.downloads))

    def test_install_with_path_blocks(self):
        code = self.run_install(no_autostart=True, no_path=False)
        self.assertEqual(code, 0)
        cfg = config_mod.load_config(self.paths)
        self.assertTrue(cfg["path_modified"])
        if os.name == "nt":
            self.assertEqual(len(self.win_path_calls), 1)
        else:
            self.assertIn(str(self.home / ".profile"), cfg["profile_blocks"])
            self.assertIn(installer.PATH_BEGIN, (self.home / ".profile").read_text())


class SystemdUnitTest(TempCase):
    def test_unit_template_working_directory_is_unquoted(self):
        text = installer.UNIT_TEMPLATE.format(app="/home/u/.local/share/code-unlimited/app")
        self.assertIn("WorkingDirectory=/home/u/.local/share/code-unlimited/app\n", text)
        self.assertNotIn('WorkingDirectory="', text)

    def test_systemd_install_removes_desktop_fallback(self):
        desktop = self.paths.autostart_dir / "code-unlimited.desktop"
        desktop.parent.mkdir(parents=True, exist_ok=True)
        desktop.write_text("old", encoding="utf-8")
        result = mock.Mock(returncode=0, stdout="", stderr="")
        logs = []
        with mock.patch.object(installer, "_systemctl", return_value=result):
            kind = installer.autostart_install(self.paths, {}, logs.append)
        self.assertEqual(kind, "systemd")
        unit = (self.paths.systemd_user_dir / "code-unlimited.service").read_text(encoding="utf-8")
        self.assertIn(f"WorkingDirectory={self.paths.app_dir}\n", unit)
        self.assertFalse(desktop.exists())
        self.assertTrue(any("desktop autostart" in m for m in logs))


class ServiceSyncTest(TempCase):
    def test_sync_restarts_only_running_service(self):
        cfg = {"service_env": {"path": "/x", "previous": {}, "written": {}}}
        with mock.patch.object(installer, "find_real_opencode", return_value="/x/opencode"), \
                mock.patch.object(installer.service_control, "is_running", return_value=False), \
                mock.patch.object(installer.service_control, "restart") as restart:
            installer._sync_opencode_service(self.paths, cfg, lambda m: None)
        restart.assert_not_called()
        with mock.patch.object(installer, "find_real_opencode", return_value="/x/opencode"), \
                mock.patch.object(installer.service_control, "is_running", return_value=True), \
                mock.patch.object(installer.service_control, "restart") as restart:
            installer._sync_opencode_service(self.paths, cfg, lambda m: None)
        restart.assert_called_once_with("/x/opencode")

    def test_sync_warns_when_restart_fails(self):
        cfg = {"service_env": {"path": "/x", "previous": {}, "written": {}}}
        logs = []
        with mock.patch.object(installer, "find_real_opencode", return_value="/x/opencode"), \
                mock.patch.object(installer.service_control, "is_running", return_value=True), \
                mock.patch.object(installer.service_control, "restart",
                                  side_effect=installer.service_control.ServiceControlError("boom")):
            installer._sync_opencode_service(self.paths, cfg, logs.append)
        self.assertTrue(any("boom" in m for m in logs))


class ServiceStopTest(TempCase):
    def test_looks_like_service_cmdline(self):
        self.assertTrue(installer._looks_like_service_cmdline(
            "/home/u/.local/bin/opencode serve --service"))
        self.assertFalse(installer._looks_like_service_cmdline("/usr/bin/other --service"))
        self.assertFalse(installer._looks_like_service_cmdline("opencode run chat"))

    def test_process_cmdline_linux_and_windows(self):
        with mock.patch.object(installer.Path, "read_bytes",
                               return_value=b"opencode\x00serve\x00--service\x00"):
            self.assertEqual(installer._process_cmdline(4321, windows=False),
                             "opencode serve --service")
        proc = mock.Mock(returncode=0, stdout="C:\\OpenCode\\opencode.exe serve --service\r\n",
                         stderr="")
        with mock.patch.object(installer.subprocess, "run", return_value=proc) as run:
            self.assertEqual(installer._process_cmdline(4321, windows=True),
                             "C:\\OpenCode\\opencode.exe serve --service")
        script = run.call_args[0][0][-1]
        self.assertIn("Win32_Process", script)
        self.assertIn("ProcessId=4321", script)
        with mock.patch.object(installer.subprocess, "run", side_effect=OSError("nope")):
            self.assertEqual(installer._process_cmdline(4321, windows=True), "")
        with mock.patch.object(installer.Path, "read_bytes", side_effect=OSError("nope")):
            self.assertEqual(installer._process_cmdline(4321, windows=False), "")

    def test_fallback_kills_only_verified_service(self):
        paths = self.paths
        paths.opencode_service_registration.parent.mkdir(parents=True)
        paths.opencode_service_registration.write_text(json.dumps({"pid": 4321, "url": "http://127.0.0.1:4096"}))
        logs = []
        with mock.patch.object(installer, "find_real_opencode", return_value=""), \
                mock.patch.object(installer, "pid_alive", return_value=True), \
                mock.patch.object(installer, "_is_opencode_service_process", return_value=False), \
                mock.patch.object(installer, "terminate_pid") as term:
            self.assertFalse(installer._stop_opencode_service(paths, {}, logs.append))
        term.assert_not_called()
        with mock.patch.object(installer, "find_real_opencode", return_value=""), \
                mock.patch.object(installer, "pid_alive", return_value=True), \
                mock.patch.object(installer, "_is_opencode_service_process", return_value=True), \
                mock.patch.object(installer, "terminate_pid") as term:
            self.assertTrue(installer._stop_opencode_service(paths, {}, logs.append))
        term.assert_called_once_with(4321)


class UninstallTest(TempCase):
    def test_uninstall_removes_only_owned_things(self):
        paths = self.paths
        # fake installed app
        (paths.package_dir).mkdir(parents=True)
        (paths.package_dir / "__init__.py").write_text("")
        (paths.guard_dir).mkdir(parents=True)
        (paths.guard_dir / "state.json").write_text("{}")
        (paths.vendor_opencode_dir).mkdir(parents=True)
        (paths.vendor_opencode_bin).write_text("oc")
        # usque owned
        paths.bin_dir.mkdir(parents=True)
        paths.usque_bin.write_text("usque")
        # shims
        installer.write_shims(paths, {}, lambda m: None)
        # displaced file
        backup = paths.bin_dir / "opencode.bak.20260101"
        backup.write_text("#!/bin/sh\necho old\n")
        # profile block (Linux) / registry marker (Windows)
        cfg = config_mod.load_config(paths)
        cfg["installed_usque"] = True
        cfg["installed_opencode"] = True
        cfg["displaced_opencode"] = str(backup)
        logs = []
        win_removed = []
        if os.name == "nt":
            cfg["path_modified"] = True
        else:
            installer.linux_path_add(paths, cfg, logs.append)
        config_mod.save_config(paths, cfg)
        # user files that must survive
        user_oc = self.home / "user-opencode"
        user_oc.write_text("keep me")
        user_chats = paths.opencode_data / "opencode.db"
        user_chats.parent.mkdir(parents=True)
        user_chats.write_text("chat data")
        patches = [
            mock.patch.object(installer, "control_status", return_value=None),
            mock.patch.object(installer, "windows_startup_dir",
                              return_value=self.root / "Startup"),
            mock.patch.object(installer, "windows_path_remove",
                              side_effect=lambda *a: win_removed.append(1)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        code = installer.uninstall(paths, logs.append)
        self.assertEqual(code, 0)
        self.assertFalse(paths.data.exists())
        self.assertFalse(paths.config.exists())
        self.assertFalse(paths.usque_bin.exists())
        self.assertTrue(paths.shim_path.is_file())
        self.assertEqual(paths.shim_path.read_text(), "#!/bin/sh\necho old\n")
        self.assertFalse(paths.cli_shim_path.exists())
        self.assertTrue(user_oc.is_file())
        self.assertTrue(user_chats.is_file())
        if os.name == "nt":
            self.assertEqual(win_removed, [1])
        else:
            profile = (self.home / ".profile").read_text()
            self.assertNotIn(installer.PATH_BEGIN, profile)

    def test_uninstall_restores_service_env_and_stops_service(self):
        paths = self.paths
        (paths.package_dir).mkdir(parents=True)
        (paths.package_dir / "__init__.py").write_text("")
        cfg = config_mod.load_config(paths)
        service_env.apply_service_env(paths, cfg, lambda m: None)
        data = json.loads(paths.opencode_service_config.read_text(encoding="utf-8"))
        data["password"] = "pw"
        paths.opencode_service_config.write_text(json.dumps(data), encoding="utf-8")
        service_env.apply_service_env(paths, cfg, lambda m: None)
        config_mod.save_config(paths, cfg)
        logs = []
        with mock.patch.object(installer, "control_status", return_value=None), \
                mock.patch.object(installer, "windows_startup_dir", return_value=self.root / "Startup"), \
                mock.patch.object(installer.service_control, "stop") as stop, \
                mock.patch.object(installer, "find_real_opencode", return_value="/x/opencode"), \
                mock.patch.object(installer, "terminate_pid") as term:
            code = installer.uninstall(paths, logs.append)
        self.assertEqual(code, 0)
        stop.assert_called_once_with("/x/opencode")
        term.assert_not_called()
        restored = json.loads(paths.opencode_service_config.read_text(encoding="utf-8"))
        self.assertEqual(restored, {"password": "pw"})
        self.assertFalse(paths.config.exists())

    def test_uninstall_keeps_config_when_service_env_restore_fails(self):
        paths = self.paths
        (paths.package_dir).mkdir(parents=True)
        (paths.package_dir / "__init__.py").write_text("")
        cfg = config_mod.load_config(paths)
        service_env.apply_service_env(paths, cfg, lambda m: None)
        config_mod.save_config(paths, cfg)
        paths.opencode_service_config.write_text("{bad", encoding="utf-8")
        logs = []
        with mock.patch.object(installer, "control_status", return_value=None), \
                mock.patch.object(installer, "windows_startup_dir", return_value=self.root / "Startup"), \
                mock.patch.object(installer, "_stop_opencode_service", return_value=False):
            code = installer.uninstall(paths, logs.append)
        self.assertEqual(code, 0)
        self.assertFalse(paths.data.exists())
        self.assertTrue(paths.config_file.is_file())
        self.assertTrue(any("could not restore" in m for m in logs))


if __name__ == "__main__":
    unittest.main()
