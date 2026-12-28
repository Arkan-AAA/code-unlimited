import json
import os
import stat
import unittest

from helpers import TempCase, make_paths

from code_unlimited import service_env


class ApplyRestoreTest(TempCase):
    def test_apply_preserves_foreign_fields_and_records_backup(self):
        cfg = {}
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({
            "password": "secret", "hostname": "127.0.0.1", "port": 4096,
            "remote": {"route": "abc"}, "env": {"KEEP": "1", "HTTPS_PROXY": "http://old:1"},
        }), encoding="utf-8")
        logs = []
        service_env.apply_service_env(self.paths, cfg, logs.append)
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["password"], "secret")
        self.assertEqual(data["hostname"], "127.0.0.1")
        self.assertEqual(data["remote"], {"route": "abc"})
        self.assertEqual(data["env"]["KEEP"], "1")
        for key in service_env.PROXY_KEYS:
            self.assertEqual(data["env"][key], "http://127.0.0.1:41000")
        for key in service_env.NO_PROXY_KEYS:
            self.assertEqual(data["env"][key], "127.0.0.1,localhost,::1")
        rec = cfg["service_env"]
        self.assertEqual(rec["path"], str(p))
        self.assertEqual(rec["previous"]["HTTPS_PROXY"], {"present": True, "value": "http://old:1"})
        self.assertEqual(rec["previous"]["HTTP_PROXY"], {"present": False, "value": ""})
        self.assertNotIn("secret", "\n".join(logs))
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_reapply_keeps_original_previous_and_restore(self):
        cfg = {}
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"password": "pw", "env": {"https_proxy": "http://orig:1"}}), encoding="utf-8")
        service_env.apply_service_env(self.paths, cfg, lambda m: None)
        changed_paths = make_paths(self.home, listen_port=42000)
        service_env.apply_service_env(changed_paths, cfg, lambda m: None)
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["env"]["https_proxy"], "http://127.0.0.1:42000")
        self.assertEqual(cfg["service_env"]["previous"]["https_proxy"],
                         {"present": True, "value": "http://orig:1"})
        logs = []
        service_env.restore_service_env(changed_paths, cfg, logs.append)
        self.assertEqual(cfg["service_env"], {})
        data = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(data["password"], "pw")
        self.assertEqual(data["env"], {"https_proxy": "http://orig:1"})

    def test_restore_removes_env_when_it_was_absent(self):
        cfg = {}
        p = self.paths.opencode_service_config
        service_env.apply_service_env(self.paths, cfg, lambda m: None)
        service_env.restore_service_env(self.paths, cfg, lambda m: None)
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {})

    def test_restore_leaves_user_modified_value(self):
        cfg = {}
        p = self.paths.opencode_service_config
        service_env.apply_service_env(self.paths, cfg, lambda m: None)
        data = json.loads(p.read_text(encoding="utf-8"))
        data["env"]["HTTPS_PROXY"] = "http://user:9"
        p.write_text(json.dumps(data), encoding="utf-8")
        logs = []
        service_env.restore_service_env(self.paths, cfg, logs.append)
        env = json.loads(p.read_text(encoding="utf-8"))["env"]
        self.assertEqual(env["HTTPS_PROXY"], "http://user:9")
        self.assertNotIn("HTTP_PROXY", env)
        self.assertTrue(any("HTTPS_PROXY" in m for m in logs))

    def test_invalid_json_is_not_overwritten(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text("{bad", encoding="utf-8")
        cfg = {}
        with self.assertRaises(service_env.ServiceEnvError):
            service_env.apply_service_env(self.paths, cfg, lambda m: None)
        self.assertEqual(p.read_text(encoding="utf-8"), "{bad")
        self.assertEqual(cfg, {})

    def test_invalid_utf8_and_unencodable_json_raise_service_env_error(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        for raw in (b"\xff\xfe", b'{"note": "\\ud800"}'):
            p.write_bytes(raw)
            cfg = {}
            with self.assertRaises(service_env.ServiceEnvError):
                service_env.apply_service_env(self.paths, cfg, lambda m: None)
            self.assertEqual(p.read_bytes(), raw)
            self.assertEqual(cfg, {})
            ok, _detail = service_env.check_service_env(self.paths)
            self.assertFalse(ok)

    def test_restore_invalid_utf8_raises_and_keeps_record(self):
        cfg = {}
        p = self.paths.opencode_service_config
        service_env.apply_service_env(self.paths, cfg, lambda m: None)
        record = dict(cfg["service_env"])
        p.write_bytes(b"\xff\xfe")
        with self.assertRaises(service_env.ServiceEnvError):
            service_env.restore_service_env(self.paths, cfg, lambda m: None)
        self.assertEqual(cfg["service_env"], record)
        self.assertEqual(p.read_bytes(), b"\xff\xfe")

    def test_persist_runs_before_service_json_is_written(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text('{"password": "pw"}', encoding="utf-8")
        cfg = {}
        seen = []
        service_env.apply_service_env(
            self.paths, cfg, lambda m: None,
            persist=lambda: seen.append(json.loads(p.read_text(encoding="utf-8"))),
        )
        self.assertEqual(seen, [{"password": "pw"}])
        self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["env"]["HTTPS_PROXY"],
                         self.paths.proxy_url)

    def test_persist_failure_does_not_write_service_json(self):
        p = self.paths.opencode_service_config
        p.parent.mkdir(parents=True)
        p.write_text('{"password": "pw"}', encoding="utf-8")
        cfg = {}
        with self.assertRaises(service_env.ServiceEnvError):
            service_env.apply_service_env(
                self.paths, cfg, lambda m: None,
                persist=lambda: (_ for _ in ()).throw(OSError("disk full")),
            )
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {"password": "pw"})
        self.assertNotIn("service_env", cfg)
        self.assertEqual(list(p.parent.glob("*.tmp.*")), [])

    def test_restore_noop_when_managed_keys_already_absent(self):
        cfg = {}
        p = self.paths.opencode_service_config
        service_env.apply_service_env(self.paths, cfg, lambda m: None)
        data = json.loads(p.read_text(encoding="utf-8"))
        data.pop("env")
        p.write_text(json.dumps(data), encoding="utf-8")
        logs = []
        service_env.restore_service_env(self.paths, cfg, logs.append)
        self.assertEqual(logs, [])
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")), {})

    def test_path_change_restores_old_file_then_applies_new(self):
        old = self.paths.opencode_service_config
        old_cfg = {}
        service_env.apply_service_env(self.paths, old_cfg, lambda m: None)
        new_dir = self.root / "new-oc"
        new_paths = make_paths(self.home, opencode_config_dir=new_dir)
        service_env.apply_service_env(new_paths, old_cfg, lambda m: None)
        self.assertEqual(json.loads(old.read_text(encoding="utf-8")).get("env"), None)
        self.assertIn("env", json.loads((new_dir / "service.json").read_text(encoding="utf-8")))
        self.assertEqual(old_cfg["service_env"]["path"], str(new_dir / "service.json"))


class CheckTest(TempCase):
    def test_check_ok_missing_mismatch_and_invalid(self):
        ok, detail = service_env.check_service_env(self.paths)
        self.assertFalse(ok)
        self.assertIn("missing", detail)
        service_env.apply_service_env(self.paths, {}, lambda m: None)
        ok, detail = service_env.check_service_env(self.paths)
        self.assertTrue(ok)
        self.assertIn("http://127.0.0.1:41000", detail)
        p = self.paths.opencode_service_config
        data = json.loads(p.read_text(encoding="utf-8"))
        data["env"]["HTTPS_PROXY"] = "http://wrong:1"
        p.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(service_env.check_service_env(self.paths)[0])
        p.write_text("{bad", encoding="utf-8")
        ok, detail = service_env.check_service_env(self.paths)
        self.assertFalse(ok)
        self.assertIn("not valid JSON", detail)
