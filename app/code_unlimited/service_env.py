"""Manage proxy environment in OpenCode's shared background service config."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from .paths import Paths

PROXY_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")
MANAGED_KEYS = PROXY_KEYS + NO_PROXY_KEYS
LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"


class ServiceEnvError(RuntimeError):
    """Raised when service.json cannot be safely read or written."""


def _read(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise ServiceEnvError(f"{path}: cannot read: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ServiceEnvError(f"{path}: not valid JSON") from exc
    if not isinstance(data, dict):
        raise ServiceEnvError(f"{path}: top-level JSON value must be an object")
    if "env" in data:
        env = data["env"]
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in env.items()
        ):
            raise ServiceEnvError(f"{path}: env must be an object of string values")
    return data


def _load(path: Path) -> Dict[str, Any]:
    data = _read(path)
    return {} if data is None else data


def _save(path: Path, data: Dict[str, Any],
          before_replace: Optional[Callable[[], None]] = None) -> None:
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        if before_replace is not None:
            try:
                before_replace()
            except ServiceEnvError:
                raise
            except (OSError, UnicodeError) as exc:
                raise ServiceEnvError(
                    f"cannot save code-unlimited config before writing {path}: {exc}"
                ) from exc
        os.replace(tmp, path)
    except ServiceEnvError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    except (OSError, UnicodeError) as exc:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise ServiceEnvError(f"{path}: cannot write: {exc}") from exc
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def desired_env(paths: Paths) -> Dict[str, str]:
    env = {key: paths.proxy_url for key in PROXY_KEYS}
    env.update({key: LOOPBACK_NO_PROXY for key in NO_PROXY_KEYS})
    return env


def _restore_record(path: Path, record: Dict[str, Any], log) -> None:
    data = _read(path)
    if data is None:
        return
    env = dict(data.get("env") or {})
    written = record.get("written")
    if not isinstance(written, dict):
        written = {}
    previous = record.get("previous")
    if not isinstance(previous, dict):
        previous = {}
    changed = False

    for key in MANAGED_KEYS:
        expected = written.get(key)
        if not isinstance(expected, str):
            continue
        if key not in env:
            continue
        if env[key] != expected:
            log(f"service env: {key} was changed manually; leaving it")
            continue
        prev = previous.get(key)
        if isinstance(prev, dict) and prev.get("present"):
            value = prev.get("value", "")
            env[key] = value if isinstance(value, str) else str(value)
        else:
            env.pop(key, None)
        changed = True

    if not changed:
        return
    if env:
        data["env"] = env
    else:
        data.pop("env", None)
    _save(path, data)
    log(f"restored OpenCode service env in {path}")


def apply_service_env(paths: Paths, cfg: Dict[str, Any], log,
                      persist: Optional[Callable[[], None]] = None) -> None:
    path = paths.opencode_service_config
    data = _load(path)
    record = cfg.get("service_env")
    if not isinstance(record, dict):
        record = {}
    old_path = record.get("path")
    previous = record.get("previous") if isinstance(record.get("previous"), dict) else {}
    if isinstance(old_path, str) and old_path and old_path != str(path):
        try:
            _restore_record(Path(old_path), record, log)
        except ServiceEnvError as exc:
            log(f"warning: could not restore previous OpenCode service env at {old_path}: {exc}")
        previous = {}

    env = dict(data.get("env") or {})
    new_previous: Dict[str, Dict[str, Any]] = {}
    for key in MANAGED_KEYS:
        existing = previous.get(key)
        if isinstance(existing, dict) and "present" in existing:
            value = existing.get("value", "")
            new_previous[key] = {
                "present": bool(existing.get("present")),
                "value": value if isinstance(value, str) else str(value),
            }
        else:
            present = key in env
            new_previous[key] = {"present": present, "value": env.get(key, "") if present else ""}

    desired = desired_env(paths)
    env.update(desired)
    data["env"] = env
    had_record = "service_env" in cfg
    old_record = cfg.get("service_env")
    cfg["service_env"] = {
        "path": str(path),
        "previous": new_previous,
        "written": desired,
    }
    try:
        _save(path, data, before_replace=persist)
    except BaseException:
        if had_record:
            cfg["service_env"] = old_record
        else:
            cfg.pop("service_env", None)
        raise
    log(f"configured OpenCode service env in {path}")


def restore_service_env(paths: Paths, cfg: Dict[str, Any], log) -> None:
    record = cfg.get("service_env")
    if not isinstance(record, dict) or not record:
        return
    path_raw = record.get("path")
    if not isinstance(path_raw, str) or not path_raw:
        return
    _restore_record(Path(path_raw), record, log)
    cfg["service_env"] = {}


def check_service_env(paths: Paths) -> Tuple[bool, str]:
    path = paths.opencode_service_config
    try:
        data = _read(path)
    except ServiceEnvError as exc:
        return False, str(exc)
    if data is None:
        return False, f"{path} is missing — reinstall"
    env = data.get("env")
    if not isinstance(env, dict):
        return False, f"{path}: env is missing — reinstall"
    problems = []
    url = paths.proxy_url
    for key in PROXY_KEYS:
        if env.get(key) != url:
            problems.append(key)
    for key in NO_PROXY_KEYS:
        value = env.get(key)
        if not isinstance(value, str):
            problems.append(key)
            continue
        entries = {part.strip() for part in value.split(",") if part.strip()}
        if not {"127.0.0.1", "localhost", "::1"}.issubset(entries):
            problems.append(key)
    if problems:
        return False, f"{path}: service env mismatch for {', '.join(problems)} — reinstall"
    return True, f"{path} (HTTP(S)_PROXY -> {url})"
