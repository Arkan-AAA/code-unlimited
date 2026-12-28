import json
import os
import time
import unittest
from pathlib import Path

from helpers import TempCase, make_paths

from code_unlimited import config as config_mod
from code_unlimited import state
from code_unlimited.paths import Paths


class PathsTest(TempCase):
    def test_from_env_overrides(self):
        home = self.root / "h2"
        env = {
            "CU_HOME": str(home),
            "CU_DATA_HOME": str(self.root / "d"),
            "CU_CONFIG_HOME": str(self.root / "c"),
            "CU_BIN_DIR": str(self.root / "b"),
            "CU_OPENCODE_DATA": str(self.root / "oc"),
            "CU_LISTEN_PORT": "45000",
            "CU_USQUE_PORT": "45001",
            "CU_CONTROL_PORT": "45009",
            "CU_REAL_BIN": "/x/opencode",
            "CU_USQUE_BIN": "/x/usque",
        }
        p = Paths.from_env(env)
        self.assertEqual(p.home, home)
        self.assertEqual(p.data, self.root / "d")
        self.assertEqual(p.config, self.root / "c")
        self.assertEqual(p.bin_dir, self.root / "b")
        self.assertEqual(p.opencode_data, self.root / "oc")
        self.assertEqual((p.listen_port, p.usque_port, p.control_port), (45000, 45001, 45009))
        self.assertEqual(p.proxy_url, "http://127.0.0.1:45000")
        self.assertEqual(p.state_file, self.root / "d" / "guard" / "state.json")
        self.assertEqual(p.config_file, self.root / "c" / "config.json")
        self.assertEqual(p.usque_config, self.root / "c" / "usque" / "config.json")
        self.assertEqual(p.opencode_log, self.root / "oc" / "log" / "opencode.log")
        self.assertEqual(p.real_bin_env, "/x/opencode")
        self.assertEqual(p.usque_bin, Path("/x/usque"))

    def test_defaults_and_bad_port(self):
        home = self.root / "h3"
        p = Paths.from_env({"CU_HOME": str(home)})
        self.assertEqual(p.data, home / ".local" / "share" / "code-unlimited")
        self.assertEqual(p.listen_port, 40000)
        self.assertEqual((p.usque_port, p.control_port), (40001, 40009))
        self.assertEqual(p.shim_path.name, "opencode.cmd" if os.name == "nt" else "opencode")
        with self.assertRaises(ValueError):
            Paths.from_env({"CU_HOME": str(home), "CU_LISTEN_PORT": "nope"})
        with self.assertRaises(ValueError):
            Paths.from_env({"CU_HOME": str(home), "CU_LISTEN_PORT": "70000"})


class PathsOpenCodeTest(TempCase):
    def test_xdg_roots_and_service_paths(self):
        home = self.root / "h4"
        p = Paths.from_env({
            "HOME": str(home),
            "XDG_DATA_HOME": str(self.root / "xd"),
            "XDG_CONFIG_HOME": str(self.root / "xc"),
            "XDG_STATE_HOME": str(self.root / "xs"),
        })
        self.assertEqual(p.opencode_data, self.root / "xd" / "opencode")
        self.assertEqual(p.opencode_config_dir, self.root / "xc" / "opencode")
        self.assertEqual(p.opencode_state_dir, self.root / "xs" / "opencode")
        self.assertEqual(p.opencode_service_config, self.root / "xc" / "opencode" / "service.json")
        self.assertEqual(p.opencode_service_registration, self.root / "xs" / "opencode" / "service.json")

    def test_config_dir_override_and_cu_home_isolation(self):
        home = self.root / "h5"
        custom = self.root / "custom-oc"
        p = Paths.from_env({
            "CU_HOME": str(home),
            "OPENCODE_CONFIG_DIR": str(custom),
            "XDG_DATA_HOME": str(self.root / "xd"),
            "XDG_CONFIG_HOME": str(self.root / "xc"),
            "XDG_STATE_HOME": str(self.root / "xs"),
        })
        self.assertEqual(p.opencode_config_dir, custom)
        self.assertEqual(p.opencode_service_config, custom / "service.json")
        self.assertEqual(p.opencode_data, home / ".local" / "share" / "opencode")
        self.assertEqual(p.opencode_state_dir, home / ".local" / "state" / "opencode")


class ConfigTest(TempCase):
    def test_roundtrip_and_defaults(self):
        cfg = config_mod.load_config(self.paths)
        self.assertEqual(cfg["version"], "0.1.3")
        self.assertIsInstance(cfg["profile_blocks"], list)
        self.assertEqual(cfg["service_env"], {})
        cfg["service_env"]["path"] = "/x"
        self.assertEqual(config_mod.load_config(self.paths)["service_env"], {})
        cfg = config_mod.load_config(self.paths)
        cfg["real_opencode"] = "/usr/bin/opencode"
        cfg["profile_blocks"] = ["/h/.profile"]
        config_mod.save_config(self.paths, cfg)
        again = config_mod.load_config(self.paths)
        self.assertEqual(again["real_opencode"], "/usr/bin/opencode")
        self.assertEqual(again["profile_blocks"], ["/h/.profile"])

    def test_corrupt_config_falls_back(self):
        self.paths.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.paths.config_file.write_text("{bad", encoding="utf-8")
        cfg = config_mod.load_config(self.paths)
        self.assertEqual(cfg["version"], "0.1.3")
        self.assertEqual(cfg["profile_blocks"], [])


class StateTest(TempCase):
    def test_load_defaults_and_roundtrip(self):
        st = state.load_state(self.paths.state_file)
        self.assertEqual(st["hops"], 0)
        self.assertEqual(st["burnt_until"], {})
        st["hops"] = 3
        st["current"] = "2a09:bac5:47ee:2969::1"
        state.save_state(self.paths.state_file, st)
        again = state.load_state(self.paths.state_file)
        self.assertEqual(again["hops"], 3)
        self.assertEqual(again["current"], "2a09:bac5:47ee:2969::1")
        # corrupt file -> defaults
        self.paths.state_file.write_text("not json", encoding="utf-8")
        self.assertEqual(state.load_state(self.paths.state_file)["hops"], 0)

    def test_usque_transport_roundtrip(self):
        st = state.load_state(self.paths.state_file)
        self.assertEqual(st["usque_transport"], "")
        st["usque_transport"] = "http2"
        state.save_state(self.paths.state_file, st)
        again = state.load_state(self.paths.state_file)
        self.assertEqual(again["usque_transport"], "http2")

    def test_m64_and_burn(self):
        self.assertEqual(state.m64("2A09:BAC5:47EE:2969:0:0:420:1A"), "2a09:bac5:47ee:2969")
        now = 1_800_000_000
        st = state.default_state()
        state.burn(st, "2a09:bac5:47ee:2969::420:1a", now)
        self.assertEqual(st["blacklist"], ["2a09:bac5:47ee:2969"])
        self.assertTrue(state.burnt(st, "2a09:bac5:47ee:2969:ffff::1", now))
        self.assertFalse(state.burnt(st, "2a09:bac5:47ef:2969::1", now))
        self.assertFalse(state.burnt(st, "", now))
        # after reset the block is expired/pruned on next burn
        reset = state.next_reset(now)
        self.assertGreater(reset, now)
        later = reset + 10
        state.burn(st, "2a09:bac5:47ef:0001::1", later)
        self.assertEqual(list(st["burnt_until"].keys()), ["2a09:bac5:47ef:0001"])

    def test_next_reset_boundaries(self):
        import calendar
        # 2026-12-17 00:30 UTC -> same day 01:05
        t = calendar.timegm((2026, 12, 17, 0, 30, 0, 0, 0, 0))
        r = state.next_reset(t)
        self.assertEqual(r, calendar.timegm((2026, 12, 17, 1, 5, 0, 0, 0, 0)))
        # 02:00 UTC -> next day 01:05
        t2 = calendar.timegm((2026, 12, 17, 2, 0, 0, 0, 0, 0))
        self.assertEqual(state.next_reset(t2), calendar.timegm((2026, 12, 18, 1, 5, 0, 0, 0, 0)))

    def test_recycle_removes_earliest(self):
        st = state.default_state()
        st["burnt_until"] = {"a:1": 200, "b:2": 100, "c:3": 300}
        st["blacklist"] = list(st["burnt_until"])
        state.recycle(st)
        self.assertEqual(set(st["burnt_until"]), {"a:1", "c:3"})
        self.assertEqual(set(st["blacklist"]), {"a:1", "c:3"})

    def test_note_wall_normal_hunt_and_backoff(self):
        st = state.default_state()
        action, msgs = state.note_wall(st, 1000)
        self.assertEqual(action, "normal")
        self.assertEqual(st["failed_hops"], 0)

        st["last_ok_hop"] = 990
        action, msgs = state.note_wall(st, 1000)
        self.assertEqual(action, "hunt")
        self.assertEqual(st["failed_hops"], 1)
        self.assertEqual(st["hop_counted"], 990)
        # same last_ok_hop does not double count
        action, msgs = state.note_wall(st, 1010)
        self.assertEqual(action, "hunt")
        self.assertEqual(st["failed_hops"], 1)

        # new hop, limit returns quickly -> increments
        st["last_ok_hop"] = 1020
        action, msgs = state.note_wall(st, 1030)
        self.assertEqual(action, "hunt")
        self.assertEqual(st["failed_hops"], 2)

        # many failed hops -> pause
        now = 1100
        for i in range(state.FAILED_MAX):
            st["last_ok_hop"] = now - 20
            action, msgs = state.note_wall(st, now)
            now += 1
        self.assertEqual(action, "pause")
        self.assertGreater(st["backoff_until"], now)
        # during backoff
        action, msgs = state.note_wall(st, now + 1)
        self.assertEqual(action, "pause")
        # after backoff expires -> resets failed_hops and continues
        after = st["backoff_until"] + 1
        action, msgs = state.note_wall(st, after)
        self.assertEqual(action, "normal")
        self.assertEqual(st["failed_hops"], 0)
        self.assertEqual(st["backoff_until"], 0)
        self.assertTrue(any("pause is over" in m for m in msgs))

    def test_note_wall_old_last_ok_resets_streak(self):
        st = state.default_state()
        st["failed_hops"] = 5
        st["last_ok_hop"] = 1000
        action, _ = state.note_wall(st, 1000 + state.REWALL + 50)
        self.assertEqual(st["failed_hops"], 0)
        self.assertEqual(action, "normal")

    def test_hopped_and_failed(self):
        st = state.default_state()
        self.assertEqual(state.hopped(st, "2a09:bac5:47ee:1::1", 500), 1)
        self.assertEqual(st["last_hop"], 500)
        self.assertEqual(st["last_ok_hop"], 500)
        self.assertEqual(st["current"], "2a09:bac5:47ee:1::1")
        state.failed(st, 700)
        self.assertEqual(st["last_hop"], 700)
        self.assertEqual(st["hops"], 1)

    def test_stuck_query(self):
        con, db = self.make_open_db()
        now = 1_800_000_000.0
        ms = int(now * 1000)
        rows = [
            ("s1", 0, "user", ms - 200_000, "{}"),
            ("s1", 1, "idle", ms - 100_000, '{"error":"provider.free-limit"}'),
            ("s2", 1, "idle", ms - 100_000, '{"error":"provider.free-limit"}'),
            ("s2", 2, "idle", ms - 50_000, '{"ok":true}'),
            ("s3", 1, "idle", ms - 31 * 60 * 1000, '{"error":"provider.free-limit"}'),
            ("s4", 1, "user", ms - 1000, "provider.free-limit"),
            ("s5", 1, "idle", ms - 1000, None),
        ]
        con.executemany("INSERT INTO session_message VALUES (?,?,?,?,?)", rows)
        con.commit()
        con.close()
        self.assertEqual(state.stuck(db, now=now), ["s1"])
        self.assertEqual(state.stuck(self.paths.opencode_data / "missing.db", now=now), [])
        # broken schema -> []
        bad = self.root / "bad.db"
        import sqlite3
        c = sqlite3.connect(str(bad))
        c.execute("CREATE TABLE nope (x)")
        c.commit()
        c.close()
        self.assertEqual(state.stuck(bad, now=now), [])

    def test_session_dirs_and_clear_drafts(self):
        con, db = self.make_open_db()
        d1 = self.root / "proj1"
        d1.mkdir()
        con.execute("INSERT INTO session_v2 VALUES (?,?)", ("s1", str(d1)))
        con.execute("INSERT INTO session_v2 VALUES (?,?)", ("s2", str(self.root / "missing")))
        con.commit()
        con.close()
        self.assertEqual(state.session_dirs(db, ["s1", "s2", "s3"]), {"s1": str(d1)})

        drafts = self.paths.opencode_drafts
        drafts.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3
        c = sqlite3.connect(str(drafts))
        c.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT)")
        c.executemany("INSERT INTO state VALUES (?,?)", [
            ("free-limit", "1"), ("go-upsell", "1"), ("x-free-limit-y", "1"),
            ("quota-exceeded", "1"), ("upsell-banner", "1"), ("theme", "dark"),
        ])
        c.commit()
        c.close()
        state.clear_drafts(drafts)
        c = sqlite3.connect(str(drafts))
        keys = {r[0] for r in c.execute("SELECT key FROM state")}
        c.close()
        self.assertEqual(keys, {"theme"})
        # missing file is a no-op
        state.clear_drafts(self.root / "no-such.sqlite")


if __name__ == "__main__":
    unittest.main()
