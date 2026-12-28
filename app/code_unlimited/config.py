"""Installer-owned configuration (config.json). Never holds WARP secrets."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import __version__
from .paths import Paths

DEFAULTS: Dict[str, Any] = {
    "version": __version__,
    "real_opencode": "",
    "installed_opencode": False,
    "installed_python": False,
    "installed_usque": False,
    "usque_version": "",
    "python_version": "",
    "displaced_opencode": "",
    "displaced_cli": "",
    "path_modified": False,
    "profile_blocks": [],
    "service_env": {},
    "autostart_kind": "",
    "installed_at": "",
    "updated_at": "",
}


def _atomic_write_json(path: Path, data: dict, mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if mode is not None and os.name != "nt":
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)


def default_config(now: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    cfg = dict(DEFAULTS)
    cfg["profile_blocks"] = []
    cfg["service_env"] = {}
    cfg["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    cfg["updated_at"] = cfg["installed_at"]
    return cfg


def load_config(paths: Paths) -> Dict[str, Any]:
    cfg = default_config()
    try:
        raw = json.loads(paths.config_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg.update(raw)
    except (OSError, ValueError):
        pass
    if not isinstance(cfg.get("profile_blocks"), list):
        cfg["profile_blocks"] = []
    return cfg


def save_config(paths: Paths, cfg: Dict[str, Any]) -> None:
    _atomic_write_json(paths.config_file, cfg, mode=0o600)
