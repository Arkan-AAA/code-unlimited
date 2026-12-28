# OpenCode Desktop Support Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Заставить Code Unlimited обслуживать OpenCode Desktop на Linux и Windows через окружение общего фонового сервиса OpenCode, не ломая CLI.

**Architecture:** Установщик записывает proxy-переменные в `env` файла `~/.config/opencode/service.json` (сохраняя прежние значения и чужие поля), перезапускает уже запущенный сервис, а при удалении восстанавливает файл и останавливает сервис. Поиск CLI отвергает GUI Desktop; `doctor` проверяет настройку.

**Tech Stack:** Python 3.10+ (stdlib only), unittest, bash/PowerShell installers, JSON, subprocess.

**Spec:** `docs/superpowers/specs/2026-12-28-desktop-support-design.md`

## Global Constraints

- Только stdlib Python >= 3.10; никаких новых зависимостей.
- Linux и Windows; тесты не должны трогать реальные `~/.config/opencode/service.json`, `~/.local/bin/opencode`, `~/.config/code-unlimited` и не ходить в сеть.
- Не менять базу Rune Desktop (`opencode.sqlite`) и `drafts.sqlite` Desktop; поддерживаются официальные сборки с `service.json` и `opencode.db`.
- Значения `service.json` (`env`) никогда не логировать; в логах только имена ключей и путь.
- `service.json`: сохранять все чужие поля/ключи, атомарная запись, mode `0600` на Unix, битый JSON не перезаписывать.
- Ошибки служебных команд `opencode service` при установке/удалении — предупреждения, не откат.
- Существующее поведение CLI-шимов, демона, PATH, автозапуска и usque не ломать.

## Review Focus

- `service.json` уже содержит `password`, `remote`, `port` и чужие `env` — всё должно сохраниться при применении и восстановлении (Task 2).
- Битый/недоступный `service.json` — файл не перезаписывается, установка CLI продолжается, `doctor` сигналит, удаление сохраняет резервную копию в `config.json` (Task 2, 5, 6, 7).
- Открытый Desktop и гонка перезапуска сервиса — при установке сервис перезапускается с новым env; при удалении сначала restore, затем stop (Task 6, 7).
- Устаревший PID в регистрации сервиса — fallback-завершение только после проверки командной строки процесса (Task 7).
- Windows `OpenCode.exe` в PATH — не должен приниматься за CLI (Task 4).

---

### Task 1: Пути OpenCode config/state в `Paths`

**Files:**
- Modify: `app/code_unlimited/paths.py`
- Modify: `tests/helpers.py`
- Modify: `tests/test_daemon_recovery.py` (конструктор `Paths(...)` в `setUp`)
- Modify: `tests/test_lane_resume.py` (конструктор `Paths(...)` в `setUp`)
- Test: `tests/test_core.py`

**Interfaces:**
- Produces: поля `Paths.opencode_config_dir: Path`, `Paths.opencode_state_dir: Path`; свойства `Paths.opencode_service_config -> Path`, `Paths.opencode_service_registration -> Path`.
- Consumes: существующий `Paths.from_env(env)`.

- [ ] **Step 1: Write failing tests in `tests/test_core.py`**

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_core.PathsOpenCodeTest -v`
Expected: FAIL with `AttributeError: 'Paths' object has no attribute 'opencode_config_dir'` / `TypeError`.

- [ ] **Step 3: Implement in `app/code_unlimited/paths.py`**

Добавить в dataclass поля после `opencode_data`:

```python
opencode_config_dir: Path
opencode_state_dir: Path
```

В `from_env`: helper

```python
def _xdg_dir(env, home: Path, key: str, fallback) -> Path:
    if not env.get("CU_HOME"):
        raw = env.get(key)
        if raw:
            return Path(raw).expanduser()
    return home.joinpath(*fallback)
```

- `opencode_data`: `CU_OPENCODE_DATA`, иначе `_xdg_dir(env, home, "XDG_DATA_HOME", (".local", "share")) / "opencode"`.
- `opencode_config_dir`: непустой `OPENCODE_CONFIG_DIR` (Path(...).expanduser()), иначе `_xdg_dir(env, home, "XDG_CONFIG_HOME", (".config",)) / "opencode"`.
- `opencode_state_dir`: `_xdg_dir(env, home, "XDG_STATE_HOME", (".local", "state")) / "opencode"`.
- Свойства: `opencode_service_config = opencode_config_dir / "service.json"`, `opencode_service_registration = opencode_state_dir / "service.json"`.

Обновить `tests/helpers.py` (`opencode_config_dir=home / ".config" / "opencode"`, `opencode_state_dir=home / ".local" / "state" / "opencode"`) и два прямых `Paths(...)` в `test_daemon_recovery.py` / `test_lane_resume.py` теми же полями от их `root`/`self.root`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_core test_daemon_recovery test_lane_resume -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/paths.py tests/helpers.py tests/test_core.py tests/test_daemon_recovery.py tests/test_lane_resume.py
git commit -m "paths: add OpenCode config and state service paths"
```

---

### Task 2: Модуль окружения сервиса `service_env.py`

**Files:**
- Create: `app/code_unlimited/service_env.py`
- Test: `tests/test_service_env.py`

**Interfaces:**
- Consumes: `Paths.opencode_service_config` из Task 1.
- Produces:
  - `PROXY_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")`, `NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")`, `MANAGED_KEYS = PROXY_KEYS + NO_PROXY_KEYS`, `LOOPBACK_NO_PROXY = "127.0.0.1,localhost,::1"`.
  - `class ServiceEnvError(RuntimeError)`.
  - `desired_env(paths: Paths) -> Dict[str, str]`.
  - `apply_service_env(paths: Paths, cfg: Dict[str, Any], log) -> None`: пишет 6 ключей в `service.json`, сохраняет `cfg["service_env"] = {"path": str(path), "previous": {key: {"present": bool, "value": str}}, "written": {key: str}}`; повторный вызов сохраняет исходный `previous`.
  - `restore_service_env(paths: Paths, cfg: Dict[str, Any], log) -> None`: восстанавливает только ключи, чьё текущее значение равно `written`; при пустом `env` удаляет ключ `env`; при успехе ставит `cfg["service_env"] = {}`; бросает `ServiceEnvError` при битом/нечитаемом файле.
  - `check_service_env(paths: Paths) -> Tuple[bool, str]`: `True, "<path> (HTTP(S)_PROXY -> <proxy_url>)"` либо `False, <причина без секретов>`.

- [ ] **Step 1: Write failing tests in `tests/test_service_env.py`**

Использовать `TempCase` из `helpers`. Тесты:

```python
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

    def test_path_change_restores_old_file_then_applies_new(self):
        old = self.paths.opencode_service_config
        service_env.apply_service_env(self.paths, {}, lambda m: None)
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
```

Примечание: в `test_path_change...` первая строка `apply` для чистоты не обязательна; оставить только вторую с `old_cfg = {}` (иначе `old` создаётся и восстанавливается корректно). Достаточно:
```python
old_cfg = {}
service_env.apply_service_env(self.paths, old_cfg, lambda m: None)
...
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_service_env -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'code_unlimited.service_env'`).

- [ ] **Step 3: Implement `app/code_unlimited/service_env.py`**

Реализация:
- `_load(path)`: нет файла → `{}`; `read_text(encoding="utf-8")`; JSON `dict`; если есть `env`, это dict[str, str]; иначе `ServiceEnvError` с путём (без содержимого).
- `_save(path, data)`: `path.parent.mkdir(parents=True, exist_ok=True)`; запись во временный `path.name + f".tmp.{os.getpid()}"` с `json.dumps(data, ensure_ascii=False, indent=2) + "\n"`; `os.chmod(tmp, 0o600)` на `os.name != "nt"`; `os.replace`; `OSError` → `ServiceEnvError`.
- `desired_env`: 4 proxy-ключа → `paths.proxy_url`, 2 no_proxy → `LOOPBACK_NO_PROXY`.
- `apply_service_env`: прочитать файл; если в `cfg["service_env"]` есть запись с другим `path`, сначала `_restore_record(old_path, record, log)` в try/except `ServiceEnvError` (warning) и начать с пустой записи; иначе сохранить `previous`. Для каждого `MANAGED_KEYS`, если ключа нет в `previous`, записать `{"present": key in env, "value": env.get(key, "")}`. Записать `desired_env` в `env` (мерж поверх чужих ключей), сохранить файл, обновить `cfg["service_env"]`, залогировать только путь.
- `_restore_record(path, record, log)`: `_load(path)`; если файла нет — ничего не делать; для каждого `MANAGED_KEYS` с `written` значением: если ключ есть в `env` и равен `written` — вернуть `previous` (`present` → значение, иначе удалить ключ); если ключ есть и не равен — лог `service env: <KEY> was changed manually; leaving it`; если ключа нет — не трогать. Если `env` пуст — `data.pop("env", None)`, иначе `data["env"] = env`; `_save`.
- `restore_service_env`: если `cfg.get("service_env")` не dict/пуст/нет `path` — просто вернуть; иначе `_restore_record(Path(record["path"]), record, log)`, затем `cfg["service_env"] = {}`.
- `check_service_env`: нет файла → `(False, f"{path} is missing — reinstall")`; ошибка загрузки → `(False, str(exc))`; проверить 4 proxy-ключа на равенство `paths.proxy_url`; для `NO_PROXY`/`no_proxy` разбить по запятой, trim, требовать наличие `127.0.0.1`, `localhost`, `::1`; иначе `(False, f"{path}: ... — reinstall")`; успех `(True, f"{path} (HTTP(S)_PROXY -> {paths.proxy_url})")`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_service_env -v`
Expected: PASS (все тесты).

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/service_env.py tests/test_service_env.py
git commit -m "service-env: manage OpenCode background service proxy environment"
```

---

### Task 3: Управление сервисом OpenCode `service_control.py`

**Files:**
- Create: `app/code_unlimited/service_control.py`
- Test: `tests/test_service_control.py`

**Interfaces:**
- Produces:
  - `class ServiceControlError(RuntimeError)`.
  - `is_running(cli: str, timeout: float = 15.0) -> bool`.
  - `restart(cli: str, timeout: float = 120.0) -> str`.
  - `stop(cli: str, timeout: float = 120.0) -> str`.

- [ ] **Step 1: Write failing tests in `tests/test_service_control.py`**

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_service_control -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `app/code_unlimited/service_control.py`**

`_run(cli: str, action: str, timeout: float) -> str`: `subprocess.run([cli, "service", action], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, creationflags=...)` (на Windows `creationflags=procs.creationflags(hidden=True, new_group=False)`); `OSError`/`SubprocessError` → `ServiceControlError(f"opencode service {action}: {exc}")`; `returncode != 0` → сообщение с кодом и `(stderr or stdout).strip()`; вернуть `(stdout or "").strip()`. Публичные функции вызывают `_run` с указанными action/timeout; `is_running` проверяет `startswith("http")`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_service_control -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/service_control.py tests/test_service_control.py
git commit -m "service-control: wrap opencode background service commands"
```

---

### Task 4: Отвергать GUI Desktop в `find_real_opencode`

**Files:**
- Modify: `app/code_unlimited/resume.py`
- Test: `tests/test_resume.py`

**Interfaces:**
- Produces: `is_desktop_gui(path, windows: Optional[bool] = None) -> bool`; `_is_executable` вызывает его и отвергает GUI.
- Consumes: `Paths.windows`.

- [ ] **Step 1: Write failing tests in `tests/test_resume.py`**

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_resume.DesktopGuiDetectionTest -v`
Expected: FAIL (`AttributeError: ... is_desktop_gui`).

- [ ] **Step 3: Implement in `app/code_unlimited/resume.py`**

`is_desktop_gui(path, windows=None) -> bool`:
- `win = os.name == "nt" if windows is None else windows`; проверить и исходный путь, и `resolve()` (try/except OSError).
- Windows: имя в нижнем регистре `opencode-desktop.exe` → True; или в родительском каталоге есть `resources/opencode-cli.exe`, `opencode-desktop.dll` или `Uninstall OpenCode.exe`; или в частях пути (нижний регистр) встречается пара соседних `"programs"` и компонент, начинающийся с `"opencode"` → True.
- Linux: имя `opencode` / `opencode-dev` / `opencode-dev-local`, родитель называется `bin`, и в `parent.parent/share/<имя>` есть `apparmor-profile` или `opencode-cli` → True.
- В `_is_executable(path, windows)`: после проверки файла/прав добавить `if is_desktop_gui(path, windows): return False`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_resume -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/resume.py tests/test_resume.py
git commit -m "resume: reject packaged OpenCode Desktop GUI binaries as CLI"
```

---

### Task 5: Проверка `service env` в `doctor`

**Files:**
- Modify: `app/code_unlimited/doctor.py`
- Test: `tests/test_cli_doctor.py`

**Interfaces:**
- Consumes: `service_env.check_service_env(paths)` из Task 2.
- Produces: строка отчёта `service env` (`[ok]` / `[fail]`).

- [ ] **Step 1: Update test fixture and add failing test in `tests/test_cli_doctor.py`**

В `DoctorTest.setUp` добавить применение service env:
```python
from code_unlimited import service_env
...
service_env.apply_service_env(self.paths, {}, lambda m: None)
```
Новый тест:
```python
    def test_missing_or_wrong_service_env_fails(self):
        path = self.paths.opencode_service_config
        data = json.loads(path.read_text(encoding="utf-8"))
        data["env"]["HTTPS_PROXY"] = "http://wrong:1"
        path.write_text(json.dumps(data), encoding="utf-8")
        code = self._run()
        self.assertEqual(code, 1)
        self.assertTrue(any(l.startswith("[fail]") and "service env" in l for l in self.lines))
```
(добавить `import json`).

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_cli_doctor.DoctorTest.test_missing_or_wrong_service_env_fails -v`
Expected: FAIL (code 0 / нет строки service env).

- [ ] **Step 3: Implement in `doctor.py`**

Импортировать `service_env`; после проверки `opencode`:
```python
ok, detail = service_env.check_service_env(paths)
if ok:
    rep.ok("service env", detail)
else:
    rep.fail("service env", detail)
```

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_cli_doctor -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/doctor.py tests/test_cli_doctor.py
git commit -m "doctor: verify OpenCode background service proxy env"
```

---

### Task 6: Установка — применить env и перезапустить запущенный сервис

**Files:**
- Modify: `app/code_unlimited/installer.py`
- Test: `tests/test_installer.py`

**Interfaces:**
- Consumes: `service_env.apply_service_env(paths, cfg, log)`, `service_control.is_running/restart`, `find_real_opencode`.
- Produces:
  - `_sync_opencode_service(paths: Paths, cfg: Dict, log: Log) -> None`: если `cfg.get("service_env")` пуст — ничего; `find_real_opencode(paths, cfg)`; если сервис запущен (`is_running`), вызвать `restart`; ошибки `ServiceControlError` и отсутствие CLI — warning в лог.
  - В `install()`: после `write_shims` применить `service_env.apply_service_env` (ловить `ServiceEnvError` → warning и продолжить), после `save_config` вызвать `_sync_opencode_service`.

- [ ] **Step 1: Write failing tests in `tests/test_installer.py`**

Добавить:
```python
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
```
В `FullInstallTest.test_full_offline_install` добавить:
```python
        svc = json.loads(self.paths.opencode_service_config.read_text(encoding="utf-8"))
        self.assertEqual(svc["env"]["HTTPS_PROXY"], self.paths.proxy_url)
        self.assertEqual(cfg["service_env"]["path"], str(self.paths.opencode_service_config))
        self.assertTrue(any("OpenCode Desktop" in m for m in self.logs))
```
Также в `FullInstallTest.setUp`/`_source` предусмотреть, что `run_install` уже патчит `code_unlimited.doctor.run_doctor`, но `_sync_opencode_service` при mocked `find_real_opencode=""` просто залогирует warning — это допустимо. Добавить тест установки с существующим `service.json`:
```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_installer -v`
Expected: FAIL (`AttributeError: ... _sync_opencode_service` / ключ `HTTPS_PROXY` отсутствует).

- [ ] **Step 3: Implement in `installer.py`**

- Импорты: `from . import service_control, service_env`.
- Добавить `_sync_opencode_service` по интерфейсу выше.
- В `install()` после `write_shims(paths, cfg, log)`:
  ```python
  try:
      service_env.apply_service_env(paths, cfg, log)
  except service_env.ServiceEnvError as exc:
      log(f"warning: OpenCode service env was not configured: {exc}")
  ```
- После `save_config(paths, cfg)` вызвать `_sync_opencode_service(paths, cfg, log)` перед `start_daemon`.
- В «Next steps» добавить строку про Desktop: `"     OpenCode Desktop: just open it (restart it once if it was already open)."` рядом с пунктом про `opencode`.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_installer -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/installer.py tests/test_installer.py
git commit -m "installer: configure and restyle OpenCode service env for Desktop"
```

---

### Task 7: Удаление — восстановить env, остановить сервис, сохранить бэкап при сбое

**Files:**
- Modify: `app/code_unlimited/installer.py`
- Test: `tests/test_installer.py`

**Interfaces:**
- Consumes: `service_env.restore_service_env`, `service_control.stop`, `find_real_opencode`, `procs.pid_alive`, `procs.terminate_pid`, `paths.opencode_service_registration`.
- Produces:
  - `_looks_like_service_cmdline(text: str) -> bool`: в нижнем регистре есть `"opencode"`, `"serve"` и `"--service"`.
  - `_process_cmdline(pid: int, windows: Optional[bool] = None) -> str`: Linux `/proc/<pid>/cmdline` с заменой NUL на пробел; Windows PowerShell `Get-CimInstance Win32_Process -Filter "ProcessId=<pid>"` → `.CommandLine`; ошибки → `""`.
  - `_is_opencode_service_process(pid: int, windows=None) -> bool`.
  - `_stop_opencode_service(paths: Paths, cfg: Dict, log: Log) -> bool`: `service_control.stop(real)` при наличии CLI; при ошибке/отсутствии CLI — прочитать регистрацию, проверить `pid_alive` и `_is_opencode_service_process`, только тогда `terminate_pid(pid)`; непроверенный PID не трогать.
  - В `uninstall()`: если `cfg["service_env"]` непуст — сначала `restore_service_env` (при `ServiceEnvError`: warning, `restore_failed=True`, не удалять `paths.config`), затем `_stop_opencode_service`; при `restore_failed` удалить `paths.data`, но оставить `paths.config`.

- [ ] **Step 1: Write failing tests in `tests/test_installer.py`**

```python
class ServiceStopTest(TempCase):
    def test_looks_like_service_cmdline(self):
        self.assertTrue(installer._looks_like_service_cmdline(
            "/home/u/.local/bin/opencode serve --service"))
        self.assertFalse(installer._looks_like_service_cmdline("/usr/bin/other --service"))
        self.assertFalse(installer._looks_like_service_cmdline("opencode run chat"))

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
```
Добавить в `UninstallTest`:
```python
    def test_uninstall_restores_service_env_and_stops_service(self):
        paths = self.paths
        (paths.package_dir).mkdir(parents=True)
        (paths.package_dir / "__init__.py").write_text("")
        cfg = config_mod.load_config(paths)
        service_env.apply_service_env(paths, cfg, lambda m: None)
        data = json.loads(paths.opencode_service_config.read_text(encoding="utf-8"))
        data["password"] = "pw"
        paths.opencode_service_config.write_text(json.dumps(data), encoding="utf-8")
        # повторно применить, чтобы запись previous не содержала password-полей; password сохранён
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
```
(добавить `from code_unlimited import service_env`.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `PYTHONPATH=app:tests python -m unittest test_installer.ServiceStopTest test_installer.UninstallTest -v`
Expected: FAIL (`AttributeError` / сервис не восстановлен).

- [ ] **Step 3: Implement in `installer.py`**

- Импортировать `pid_alive, port_open, port_owner, terminate_pid` уже есть; `json` уже есть.
- Реализовать `_looks_like_service_cmdline`, `_process_cmdline`, `_is_opencode_service_process`, `_stop_opencode_service` по интерфейсу. В `_stop_opencode_service`:
  ```python
  real = find_real_opencode(paths, cfg)
  if real:
      try:
          service_control.stop(real)
          log("stopped the OpenCode background service")
          return True
      except service_control.ServiceControlError as exc:
          log(f"warning: could not stop the OpenCode background service: {exc}")
  reg = paths.opencode_service_registration
  try:
      raw = json.loads(reg.read_text(encoding="utf-8"))
      pid = int(raw.get("pid") or 0) if isinstance(raw, dict) else 0
  except (OSError, ValueError):
      pid = 0
  if pid <= 0 or not pid_alive(pid):
      return False
  if not _is_opencode_service_process(pid, paths.windows):
      log(f"warning: registration pid {pid} is not an OpenCode service — not terminating it")
      return False
  log(f"stopping the OpenCode background service (pid {pid})")
  terminate_pid(pid)
  return True
  ```
- В `uninstall()` после `stop_existing_daemon`:
  ```python
  had_service_env = bool(cfg.get("service_env"))
  restore_failed = False
  if had_service_env:
      try:
          service_env.restore_service_env(paths, cfg, log)
      except service_env.ServiceEnvError as exc:
          restore_failed = True
          log(f"warning: could not restore the OpenCode service env: {exc}; "
              f"keeping {paths.config} with the backup")
      _stop_opencode_service(paths, cfg, log)
  ```
  В конце вместо безусловного `_rmtree(paths.config)`:
  ```python
  _rmtree(paths.data)
  if not restore_failed:
      _rmtree(paths.config)
      log("removed the code-unlimited data and config directories")
  else:
      log(f"removed code-unlimited data, but kept {paths.config} with the service env backup")
  ```
  Существующий порядок восстановления шимов/usque/PATH сохранить. В тестовом `UninstallTest.test_uninstall_removes_only_owned_things` cfg без `service_env` → `had_service_env=False`, всё как раньше.

- [ ] **Step 4: Run tests**

Run: `PYTHONPATH=app:tests python -m unittest test_installer -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app/code_unlimited/installer.py tests/test_installer.py
git commit -m "installer: restore service env and stop OpenCode service on uninstall"
```

---

### Task 8: README и финальная проверка

**Files:**
- Modify: `README.md`

**Interfaces:**
- Пользовательская документация; кода не добавляет.

- [ ] **Step 1: Update README**

- Вступление: поддержка OpenCode CLI и OpenCode Desktop на Linux и Windows.
- Установка: установщик настраивает `env` (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` в обоих регистрах) в `~/.config/opencode/service.json`, сохраняя прежние значения и пароль; если сервис OpenCode уже был запущен — перезапускает его; открытый Desktop перезапустить один раз.
- «Как это работает»: добавить, что Desktop и CLI используют общий фоновый сервис и `env` из `service.json`; базы Rune Desktop (`opencode.sqlite`) и черновики Desktop не трогаются.
- «Ограничения»: заменить строку «Обслуживается CLI-версия… приложение OpenCode Desktop не обслуживается» на: Desktop обслуживается через общий сервис; поддерживаются официальные сборки, использующие `service.json`/`opencode.db`; кастомные каналы/изолированные серверы (`service-local.json`, `opencode-<channel>.db`) не поддерживаются.
- «Удаление»: восстанавливает/удаляет только свои proxy-ключи в `service.json` и останавливает сервис; при ручном изменении ключей не перетирает их; при ошибке восстановления сохраняет `~/.config/code-unlimited` с бэкапом.

- [ ] **Step 2: Run full verification**

Run:
```bash
python -m compileall -q app
PYTHONPATH=app python -m unittest discover -s tests -v
bash -n install.sh
```
Expected: compileall exit 0, все тесты PASS, `bash -n` exit 0.

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "docs: document OpenCode Desktop support"
```
