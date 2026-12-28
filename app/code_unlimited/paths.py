"""Filesystem layout, ports and env overrides (one layout on Linux and Windows)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

APP_NAME = "code-unlimited"


def bin_name(name: str, windows: Optional[bool] = None) -> str:
    if windows is None:
        windows = os.name == "nt"
    return name + (".exe" if windows else "")


def _parse_port(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or raw == "":
        return default
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer, got {raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ValueError(f"{key} is out of range: {port}")
    return port


def _xdg_dir(env: Mapping[str, str], home: Path, key: str, fallback) -> Path:
    if not env.get("CU_HOME"):
        raw = env.get(key)
        if raw:
            return Path(raw).expanduser()
    return home.joinpath(*fallback)


@dataclass(frozen=True)
class Paths:
    home: Path
    data: Path
    config: Path
    bin_dir: Path
    opencode_data: Path
    opencode_config_dir: Path
    opencode_state_dir: Path
    listen_port: int = 40000
    usque_port: int = 40001
    control_port: int = 40009
    real_bin_env: str = ""
    usque_bin_override: str = ""

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Paths":
        env = os.environ if env is None else env
        home_raw = env.get("CU_HOME") or env.get("HOME") or env.get("USERPROFILE")
        home = Path(home_raw).expanduser() if home_raw else Path.home()

        data = Path(env.get("CU_DATA_HOME") or (home / ".local" / "share" / APP_NAME)).expanduser()
        config = Path(env.get("CU_CONFIG_HOME") or (home / ".config" / APP_NAME)).expanduser()
        bin_dir = Path(env.get("CU_BIN_DIR") or (home / ".local" / "bin")).expanduser()

        oc_raw = env.get("CU_OPENCODE_DATA")
        if oc_raw:
            opencode_data = Path(oc_raw).expanduser()
        else:
            opencode_data = _xdg_dir(env, home, "XDG_DATA_HOME", (".local", "share")) / "opencode"
        config_override = env.get("OPENCODE_CONFIG_DIR")
        if config_override:
            opencode_config_dir = Path(config_override).expanduser()
        else:
            opencode_config_dir = _xdg_dir(env, home, "XDG_CONFIG_HOME", (".config",)) / "opencode"
        opencode_state_dir = _xdg_dir(env, home, "XDG_STATE_HOME", (".local", "state")) / "opencode"

        return cls(
            home=home,
            data=data,
            config=config,
            bin_dir=bin_dir,
            opencode_data=opencode_data,
            opencode_config_dir=opencode_config_dir,
            opencode_state_dir=opencode_state_dir,
            listen_port=_parse_port(env, "CU_LISTEN_PORT", 40000),
            usque_port=_parse_port(env, "CU_USQUE_PORT", 40001),
            control_port=_parse_port(env, "CU_CONTROL_PORT", 40009),
            real_bin_env=env.get("CU_REAL_BIN", ""),
            usque_bin_override=env.get("CU_USQUE_BIN", ""),
        )

    @property
    def windows(self) -> bool:
        return os.name == "nt"

    # --- installed application -------------------------------------------
    @property
    def app_dir(self) -> Path:
        return self.data / "app"

    @property
    def package_dir(self) -> Path:
        return self.app_dir / "code_unlimited"

    @property
    def python_dir(self) -> Path:
        return self.data / "python"

    @property
    def python_exe(self) -> Path:
        return self.python_dir / "python.exe"

    @property
    def pythonw_exe(self) -> Path:
        return self.python_dir / "pythonw.exe"

    @property
    def vendor_dir(self) -> Path:
        return self.data / "vendor"

    @property
    def vendor_opencode_dir(self) -> Path:
        return self.vendor_dir / "opencode"

    @property
    def vendor_opencode_bin(self) -> Path:
        return self.vendor_opencode_dir / bin_name("opencode")

    # --- runtime state / logs --------------------------------------------
    @property
    def guard_dir(self) -> Path:
        return self.data / "guard"

    @property
    def router_dir(self) -> Path:
        return self.data / "router"

    @property
    def state_file(self) -> Path:
        return self.guard_dir / "state.json"

    @property
    def guard_log(self) -> Path:
        return self.guard_dir / "guard.log"

    @property
    def resuming_file(self) -> Path:
        return self.guard_dir / "resuming.json"

    @property
    def pid_file(self) -> Path:
        return self.guard_dir / "daemon.pid"

    @property
    def usque_log(self) -> Path:
        return self.guard_dir / "usque.log"

    @property
    def edge_log(self) -> Path:
        return self.router_dir / "edge-proxy.log"

    # --- configuration / secrets -----------------------------------------
    @property
    def config_file(self) -> Path:
        return self.config / "config.json"

    @property
    def usque_config(self) -> Path:
        return self.config / "usque" / "config.json"

    @property
    def systemd_user_dir(self) -> Path:
        return self.home / ".config" / "systemd" / "user"

    @property
    def autostart_dir(self) -> Path:
        return self.home / ".config" / "autostart"

    # --- opencode config/state/service -----------------------------------
    @property
    def opencode_service_config(self) -> Path:
        return self.opencode_config_dir / "service.json"

    @property
    def opencode_service_registration(self) -> Path:
        return self.opencode_state_dir / "service.json"

    # --- opencode data (read/resume only) --------------------------------
    @property
    def opencode_db(self) -> Path:
        return self.opencode_data / "opencode.db"

    @property
    def opencode_log(self) -> Path:
        return self.opencode_data / "log" / "opencode.log"

    @property
    def opencode_drafts(self) -> Path:
        return self.opencode_data / "drafts.sqlite"

    # --- binaries / entry points -----------------------------------------
    @property
    def usque_bin(self) -> Path:
        if self.usque_bin_override:
            return Path(self.usque_bin_override).expanduser()
        return self.bin_dir / bin_name("usque")

    @property
    def shim_path(self) -> Path:
        return self.bin_dir / ("opencode.cmd" if self.windows else "opencode")

    @property
    def cli_shim_path(self) -> Path:
        return self.bin_dir / ("code-unlimited.cmd" if self.windows else "code-unlimited")

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.listen_port}"

    @property
    def listen_addr(self) -> tuple[str, int]:
        return ("127.0.0.1", self.listen_port)

    @property
    def usque_addr(self) -> tuple[str, int]:
        return ("127.0.0.1", self.usque_port)

    @property
    def control_addr(self) -> tuple[str, int]:
        return ("127.0.0.1", self.control_port)
