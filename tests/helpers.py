import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from code_unlimited.paths import Paths


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_paths(home: Path, **overrides) -> Paths:
    kwargs = dict(
        home=home,
        data=home / ".local" / "share" / "code-unlimited",
        config=home / ".config" / "code-unlimited",
        bin_dir=home / ".local" / "bin",
        opencode_data=home / ".local" / "share" / "opencode",
        opencode_config_dir=home / ".config" / "opencode",
        opencode_state_dir=home / ".local" / "state" / "opencode",
        listen_port=41000,
        usque_port=41001,
        control_port=41009,
        real_bin_env="",
        usque_bin_override="",
    )
    kwargs.update(overrides)
    return Paths(**kwargs)


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="cu-test-")
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.paths = make_paths(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def make_executable(self, path: Path, content: bytes = b"fake-bin") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if os.name != "nt":
            os.chmod(path, 0o755)
        return path

    def make_open_db(self):
        import sqlite3
        db = self.paths.opencode_db
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE session_message (session_id TEXT, seq INTEGER, type TEXT,"
                    " time_created INTEGER, data TEXT)")
        con.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT)")
        con.commit()
        return con, db
